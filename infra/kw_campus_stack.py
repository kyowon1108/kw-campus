"""kw-campus infrastructure: public notices pipeline + public MCP (stages 1-2) and the personal bridge (stage 4)."""

from __future__ import annotations

import aws_cdk as cdk
from aws_cdk import aws_apigatewayv2 as apigw
from aws_cdk import aws_apigatewayv2_integrations as apigw_int
from aws_cdk import aws_budgets as budgets
from aws_cdk import aws_cloudwatch as cw
from aws_cdk import aws_cloudwatch_actions as cw_actions
from aws_cdk import aws_dynamodb as ddb
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_lambda_event_sources as sources
from aws_cdk import aws_logs as logs
from aws_cdk import aws_scheduler as scheduler
from aws_cdk import aws_sns as sns
from aws_cdk import aws_sns_subscriptions as subs
from aws_cdk import aws_sqs as sqs
from constructs import Construct

# Weekdays 09:00-18:59 KST, every 20 minutes (30 runs a day).
COLLECT_SCHEDULE = "cron(0/20 9-18 ? * MON-FRI *)"
# One more look on weekday evenings: closures and class cancellations are often posted the evening
# before (에브리타임, 2026-11). No weekend run: none of the first 309 notices was posted on a weekend.
EXTRA_COLLECT_SCHEDULES = {"CollectEveningSchedule": ("kw-collector-evening", "cron(0 21 ? * MON-FRI *)")}
# Ten minutes after each daytime list run: read queued notice pages (one per server, from the day's
# spare requests) and pull facts out of them with OpenAI, Claude only as the fallback (extract.py).
PAGES_SCHEDULE = "cron(10/20 9-18 ? * MON-FRI *)"
# Every night, weekends too, 22:00-23:40 KST every 20 minutes: the sweep reads again older notices with no
# finished read (sweep.py), from what the day left each server after its last list run (21:00).
SWEEP_SCHEDULE = "cron(0/20 22-23 ? * * *)"
# Every night 01:00-05:59 KST (archive.RUN_HOURS), every minute 1-7 of every ten: the archive reads older list pages once, two rounds 30 s
# apart, one page per server a round, so search finds last year's notices (archive.py). At night only: no other
# collector run (concurrency 1) starts then. All day long, a list run over a minute (www's second request, 61 s
# after the first) met the next minute's archive run and kw-collector-throttles fired five times a weekday.
# Every board was done by 2026-12-23: now a run is one DynamoDB query, kept for boards added later.
ARCHIVE_SCHEDULES = {"CollectArchiveSchedule": (
    "kw-collector-archive", "cron(" + ",".join(f"{t * 10 + 1}-{t * 10 + 7}" for t in range(6)) + " 1-5 ? * * *)")}
# Weekdays 07:30 KST: cafeteria menu / academic calendar refresh (0-2 www requests a run).
CAMPUS_SCHEDULE = "cron(30 7 ? * MON-FRI *)"
# Weekdays 08:30 KST: D-3 / D-1 reminders under announced notices (reminders.py).
REMIND_SCHEDULE = "cron(30 8 ? * MON-FRI *)"
# Weekdays 08:40 KST: the ops digest in #운영 (opsdigest.py).
OPS_DIGEST_SCHEDULE = "cron(40 8 ? * MON-FRI *)"
# Mondays 09:00 KST: have the regulations or the 학사안내 pages changed? (rulewatch.py)
RULE_WATCH_SCHEDULE = "cron(0 9 ? * MON *)"
# Per-route limits on the bridge (requests/s, burst). Each route here has its own bucket; everything
# else (the pages and downloads, junk paths) shares the stage default of 10/20. Signup-like routes get much
# less. /mcp has its own bucket, so junk on other paths can't crowd out the connectors. Agents'
# result posts have their own bucket and their own function (BRIDGE_RESULT_ROUTE), so neither other
# routes nor /mcp calls waiting on agents can starve them; a flood aimed at /device/result itself
# still competes with the agents there (per-IP limits would need WAF, which HTTP APIs don't take).
# HEAD is listed next to GET: Starlette runs the GET handler for HEAD, which opens an AUTHREQ row.
BRIDGE_ROUTE_LIMITS = {
    ("POST", "/mcp"): (5, 10),
    ("POST", "/oauth/register"): (1, 5),
    ("GET", "/oauth/authorize"): (2, 5),
    ("HEAD", "/oauth/authorize"): (2, 5),
    ("POST", "/oauth/approve"): (2, 5),
    ("POST", "/connect/claim"): (2, 5),  # answers whether a connection code is pending: no faster than approve
    ("POST", "/oauth/token"): (5, 10),
    ("POST", "/device/register"): (1, 3),
    ("POST", "/device/pair"): (2, 5),
    ("POST", "/device/grants"): (2, 5),
    ("POST", "/device/revoke"): (2, 5),
    ("POST", "/device/unlink"): (2, 5),
    ("POST", "/device/result"): (20, 40),
}
BRIDGE_RESULT_ROUTE = ("POST", "/device/result")
# Reserved concurrency. The bridge's /mcp calls can each wait up to 22 s for an agent; the result
# posts they wait for are served apart, so 20 waiting calls can't take the slots their own answers need.
BRIDGE_CONCURRENCY = 20
BRIDGE_RESULT_CONCURRENCY = 5  # a post is one or two DynamoDB calls: 5 cover the 20/s route limit
BRIDGE_4XX_ALARM = 100  # bridge 4xx answers in 5 minutes, one every 3 s on average
MONTHLY_BUDGET_USD = 5
# Lambda Web Adapter (arm64) in ap-northeast-2; serves uvicorn behind Lambda.
LWA_LAYER = "arn:aws:lambda:ap-northeast-2:753240598075:layer:LambdaAdapterLayerArm64:30"


class KwCampusStack(cdk.Stack):
    def __init__(self, scope: Construct, cid: str, *, asset_path: str, alarm_email: str | None = None, **kwargs):
        super().__init__(scope, cid, **kwargs)
        ssm_arn = f"arn:aws:ssm:{self.region}:{self.account}:parameter"
        # -c invitesSsm=0 once scripts/invites_admin.py migrate has run: invites live in kw-bridge only
        # (KW_INVITES_SSM=0 on the functions that check them) and nothing may read /kw/mcp/tokens any more.
        invites_ssm = str(self.node.try_get_context("invitesSsm")).strip() != "0"

        # deletion_protection: RETAIN only covers stack deletes; this also refuses a console or CLI
        # delete-table. Point-in-time recovery (35 days) on kw-public and kw-delivery only: notices, read
        # records and delivery records, none of them personal; a bad write or a bug can be rolled back. Never on
        # kw-bridge (below).
        pitr = ddb.PointInTimeRecoverySpecification(point_in_time_recovery_enabled=True)
        public = ddb.Table(
            self, "Public",
            table_name="kw-public",
            partition_key=ddb.Attribute(name="PK", type=ddb.AttributeType.STRING),
            sort_key=ddb.Attribute(name="SK", type=ddb.AttributeType.STRING),
            billing_mode=ddb.BillingMode.PAY_PER_REQUEST,
            time_to_live_attribute="ttl",
            stream=ddb.StreamViewType.NEW_AND_OLD_IMAGES,
            removal_policy=cdk.RemovalPolicy.RETAIN,
            deletion_protection=True,
            point_in_time_recovery_specification=pitr,
        )
        delivery = ddb.Table(
            self, "Delivery",
            table_name="kw-delivery",
            partition_key=ddb.Attribute(name="PK", type=ddb.AttributeType.STRING),
            sort_key=ddb.Attribute(name="SK", type=ddb.AttributeType.STRING),
            billing_mode=ddb.BillingMode.PAY_PER_REQUEST,
            time_to_live_attribute="ttl",
            removal_policy=cdk.RemovalPolicy.RETAIN,
            deletion_protection=True,
            point_in_time_recovery_specification=pitr,
        )
        # Bridge bookkeeping only: device public keys, OAuth clients/codes/refresh tokens, live
        # WebSocket connections, and 2-minute ciphertext. No KLAS credentials or plaintext data.
        # No point-in-time recovery on purpose: /privacy promises no backups, and one would keep
        # deleted rows (unlinked devices, revoked tokens) for up to 35 days.
        bridge_table = ddb.Table(
            self, "BridgeTable",
            table_name="kw-bridge",
            partition_key=ddb.Attribute(name="PK", type=ddb.AttributeType.STRING),
            sort_key=ddb.Attribute(name="SK", type=ddb.AttributeType.STRING),
            billing_mode=ddb.BillingMode.PAY_PER_REQUEST,
            time_to_live_attribute="ttl",
            removal_policy=cdk.RemovalPolicy.RETAIN,
            deletion_protection=True,
        )

        dlq = sqs.Queue(self, "DiscordDlq", queue_name="kw-discord-dlq", retention_period=cdk.Duration.days(14))
        queue = sqs.Queue(
            self, "DiscordQueue",
            queue_name="kw-discord",
            visibility_timeout=cdk.Duration.seconds(180),
            dead_letter_queue=sqs.DeadLetterQueue(queue=dlq, max_receive_count=5),
        )

        code = lambda_.Code.from_asset(asset_path)
        env = {"KW_PUBLIC_TABLE": public.table_name, "KW_DELIVERY_TABLE": delivery.table_name}

        def fn(name: str, handler: str, timeout: int, extra_env: dict | None = None,
               memory: int = 256, layers: list | None = None, retries: int | None = None,
               concurrency: int | None = None, max_event_age: cdk.Duration | None = None) -> lambda_.Function:
            log_group = logs.LogGroup(
                self, f"{name}Logs",
                log_group_name=f"/aws/lambda/kw-{name.lower()}",
                retention=logs.RetentionDays.TWO_WEEKS,
                removal_policy=cdk.RemovalPolicy.DESTROY,
            )
            return lambda_.Function(
                self, name,
                function_name=f"kw-{name.lower()}",
                runtime=lambda_.Runtime.PYTHON_3_13,
                architecture=lambda_.Architecture.ARM_64,
                handler=handler,
                code=code,
                memory_size=memory,
                timeout=cdk.Duration.seconds(timeout),
                environment={**env, **(extra_env or {})},
                log_group=log_group,
                layers=layers,
                retry_attempts=retries,
                reserved_concurrent_executions=concurrency,
                max_event_age=max_event_age,
            )

        # Up to 12 requests a run (www, E1-E5, two Wix hosts, the 총동문회, 총학생회 and 현장실습 servers, www
        # again after a 61 s wait), each bounded by fetch.WORST_CASE_S; a collector with less time left than
        # that skips its request (most runs need far fewer: the Wix hosts and smallboards come every 2-4 hours).
        # retries=0: a failed or slow run must not hit the school's servers again a minute later.
        # One at a time: a manual run can never overlap a scheduled one (the 60 s gap holds), and a
        # run held back by that is dropped after 5 minutes instead of retried for hours.
        # The page runs extract with OpenAI (KW_EXTRACT_MODEL unset: extract's default gpt-5.4-mini; Claude only
        # when the OpenAI key fails: the cheaper one first, the owner's call, 2026-12-23) and read
        # a notice's images and files too (notice_assets: up to 60 s, inside the 150 s): 512 MB for parsing a
        # 15 MB PDF or HWP and sending 4 MB of images, as on the bridge, which reads the same files.
        collector = fn("Collector", "kwcampus.collector.handler", 150, {"KW_EXTRACT_PROVIDER": "openai"}, memory=512,
                       retries=0, concurrency=1, max_event_age=cdk.Duration.minutes(5))
        dispatcher = fn("Dispatcher", "kwcampus.dispatcher.handler", 30, {"KW_DISCORD_QUEUE_URL": queue.queue_url})
        sender = fn("DiscordSender", "kwcampus.discord.handler", 60)
        campus = fn("Campus", "kwcampus.campus.handler", 150, retries=0)
        # One retry, on a failed run (Lambda's async retry) and on a failed invoke (the schedule's retry policy,
        # below): the sender records each D-day level and each close in kw-delivery, so a repeated job is a no-op.
        reminders = fn("Reminders", "kwcampus.reminders.handler", 60, {"KW_DISCORD_QUEUE_URL": queue.queue_url},
                       retries=1, max_event_age=cdk.Duration.hours(1))
        # #운영: the morning digest (counts only) and the weekly regulation / 학사안내 change watcher. Both put
        # "ops" jobs on the Discord queue; the sender posts them, so neither holds a Discord secret.
        ops_digest = fn("OpsDigest", "kwcampus.opsdigest.handler", 60, {
            "KW_DISCORD_QUEUE_URL": queue.queue_url, "KW_DISCORD_DLQ_URL": dlq.queue_url,
            "KW_BRIDGE_TABLE": bridge_table.table_name}, retries=0)
        # kw-alarms → #운영 at once (opsalarm.handler): one "ops" job per alarm per 6 hours, no Discord
        # secret. Async from SNS: two retries within the hour; a retried delivery posts once (its state row).
        ops_alarm = fn("OpsAlarm", "kwcampus.opsalarm.handler", 30, {"KW_DISCORD_QUEUE_URL": queue.queue_url},
                       retries=2, max_event_age=cdk.Duration.hours(1))
        # Up to 14 pages a minute apart per server (regulations, then www): about 10 minutes at most.
        # 512 MB for parsing the 1.2 MB 다전공 page. retries=0: a failed run waits for next Monday.
        rule_watch = fn("RuleWatch", "kwcampus.rulewatch.handler", 900, {"KW_DISCORD_QUEUE_URL": queue.queue_url},
                        memory=512, retries=0, max_event_age=cdk.Duration.minutes(5))
        lwa = lambda_.LayerVersion.from_layer_version_arn(self, "LwaLayer", LWA_LAYER)
        web_env = {"AWS_LAMBDA_EXEC_WRAPPER": "/opt/bootstrap", "AWS_LWA_PORT": "8080",
                   "AWS_LWA_READINESS_CHECK_PATH": "/healthz"}
        public_mcp = fn("PublicMcp", "run.sh", 15, memory=512, layers=[lwa],
                        extra_env={**web_env, "KW_BRIDGE_TABLE": bridge_table.table_name})

        # collector: kw-public only, its own switches, no Discord secrets. /kw/collector/* also holds the
        # Anthropic and OpenAI keys (SecureString, aws/ssm key, decrypted through SSM) and the extraction cap.
        public.grant_read_write_data(collector)
        collector.add_to_role_policy(iam.PolicyStatement(
            actions=["ssm:GetParameter"], resources=[f"{ssm_arn}/kw/collector/*"]))

        # dispatcher: reads the stream, writes jobs, reads the notify switch
        # A batch the dispatcher still can't handle after the retries is skipped, and only a pointer to
        # it lands here (shard id and sequence-number range, no notice data). The records themselves
        # stay readable in the stream for 24 hours: replay them from there within a day of the
        # kw-stream-dlq alarm, or the stream records are gone (the notices themselves stay in
        # kw-public, just unannounced).
        stream_dlq = sqs.Queue(self, "StreamDlq", queue_name="kw-stream-dlq", retention_period=cdk.Duration.days(14))
        dispatcher.add_event_source(sources.DynamoEventSource(
            public,
            starting_position=lambda_.StartingPosition.LATEST,
            batch_size=25,
            retry_attempts=3,
            bisect_batch_on_error=True,
            on_failure=sources.SqsDlq(stream_dlq),
            filters=[lambda_.FilterCriteria.filter({
                "eventName": lambda_.FilterRule.or_("INSERT", "MODIFY"),
                "dynamodb": {"Keys": {"SK": {"S": lambda_.FilterRule.begins_with("N#")}}},
            })],
        ))
        queue.grant_send_messages(dispatcher)
        dispatcher.add_to_role_policy(iam.PolicyStatement(
            actions=["ssm:GetParameter"], resources=[f"{ssm_arn}/kw/collector/notify"]))

        # sender: reads notices, owns delivery records, reads Discord parameters
        sender.add_event_source(sources.SqsEventSource(queue, batch_size=5, report_batch_item_failures=True))
        public.grant_read_data(sender)
        delivery.grant_read_write_data(sender)
        sender.add_to_role_policy(iam.PolicyStatement(
            actions=["ssm:GetParameter"], resources=[f"{ssm_arn}/kw/discord/*"]))

        # reminders: reads notices, puts "remind" jobs on the Discord queue (the sender posts them), reads
        # the notify switch; no Discord secrets, no delivery records
        public.grant_read_data(reminders)
        queue.grant_send_messages(reminders)
        reminders.add_to_role_policy(iam.PolicyStatement(
            actions=["ssm:GetParameter"], resources=[f"{ssm_arn}/kw/collector/notify"]))

        # ops digest: only what the message counts. kw-public: the gate and source state rows, the notices'
        # first_seen and read record (ORIGIN#*, SRC#*), when read records began (MARK#*), the page queue's ages
        # (BODYQ); kw-bridge: the invite counters (DINVITES#*); the two Discord queues'
        # sizes and one send to the first; the KwCampus metrics and the kw-* alarms. No SSM, no table writes.
        ops_digest.add_to_role_policy(iam.PolicyStatement(
            actions=["dynamodb:GetItem"], resources=[public.table_arn],
            conditions={"ForAllValues:StringLike": {"dynamodb:LeadingKeys": ["ORIGIN#*", "SRC#*", "MARK#*"]}}))
        # The notices' Query may return only what opsdigest.QUERY_ATTRIBUTES projects (no titles; `read` is the
        # read record: counts and reasons, no text). AWS wants the key attributes in dynamodb:Attributes too:
        # the key condition names them.
        ops_digest.add_to_role_policy(iam.PolicyStatement(
            actions=["dynamodb:Query"], resources=[public.table_arn],
            conditions={"ForAllValues:StringLike": {"dynamodb:LeadingKeys": ["SRC#*"]},
                        "ForAllValues:StringEquals": {"dynamodb:Attributes": [
                            "PK", "SK", "first_seen", "seed", "removed", "read", "extract_v"]},
                        "StringEquals": {"dynamodb:Select": "SPECIFIC_ATTRIBUTES"}}))
        # The page queue's length and age: queued_at only (opsdigest.QUEUE_ATTRIBUTES), never the rows' text. The
        # projection is required (Select must be SPECIFIC_ATTRIBUTES, not merely allowed to be).
        ops_digest.add_to_role_policy(iam.PolicyStatement(
            actions=["dynamodb:Query"], resources=[public.table_arn],
            conditions={"ForAllValues:StringEquals": {"dynamodb:LeadingKeys": ["BODYQ"],
                                                      "dynamodb:Attributes": ["PK", "SK", "queued_at"]},
                        "StringEquals": {"dynamodb:Select": "SPECIFIC_ATTRIBUTES"}}))
        ops_digest.add_to_role_policy(iam.PolicyStatement(
            actions=["dynamodb:GetItem"], resources=[bridge_table.table_arn],
            conditions={"ForAllValues:StringLike": {"dynamodb:LeadingKeys": ["DINVITES#*"]}}))
        ops_digest.add_to_role_policy(iam.PolicyStatement(
            actions=["sqs:GetQueueAttributes"], resources=[queue.queue_arn, dlq.queue_arn]))
        ops_digest.add_to_role_policy(iam.PolicyStatement(actions=["sqs:SendMessage"], resources=[queue.queue_arn]))
        # GetMetricData and DescribeAlarms take no resource (an alarm ARN is refused at run time: the
        # deployed digest got AccessDenied); both only read, and the code keeps to the kw-* alarms
        ops_digest.add_to_role_policy(iam.PolicyStatement(
            actions=["cloudwatch:GetMetricData", "cloudwatch:DescribeAlarms"], resources=["*"]))
        # DescribeAlarmHistory takes the alarm resource: the digest asks one kw-* alarm at a time (AlarmName set)
        ops_digest.add_to_role_policy(iam.PolicyStatement(
            actions=["cloudwatch:DescribeAlarmHistory"],
            resources=[f"arn:aws:cloudwatch:{self.region}:{self.account}:alarm:kw-*"]))

        # alarm → #운영: its own state rows (MARK#alarm/<name>: when it last posted, how many firings it held back)
        # and one send to the Discord queue. No reads of notices, no SSM.
        ops_alarm.add_to_role_policy(iam.PolicyStatement(
            actions=["dynamodb:UpdateItem"], resources=[public.table_arn],
            conditions={"ForAllValues:StringLike": {"dynamodb:LeadingKeys": ["MARK#alarm/*"]}}))
        ops_alarm.add_to_role_policy(iam.PolicyStatement(actions=["sqs:SendMessage"], resources=[queue.queue_arn]))

        # rule watcher: the collectors' gate rows (ORIGIN#*) and its own state (RULEWATCH#*) in kw-public, the
        # collectors' kill switch, and one send to the Discord queue
        # ORIGIN# rows of the two servers it asks (rulewatch.RULE_HOST, kwnotice NOTICE_HOST) only
        rule_watch.add_to_role_policy(iam.PolicyStatement(
            actions=["dynamodb:GetItem", "dynamodb:UpdateItem"], resources=[public.table_arn],
            conditions={"ForAllValues:StringLike": {"dynamodb:LeadingKeys": [
                "ORIGIN#rule.kw.ac.kr", "ORIGIN#www.kw.ac.kr", "RULEWATCH#*"]}}))
        rule_watch.add_to_role_policy(iam.PolicyStatement(
            actions=["ssm:GetParameter"], resources=[f"{ssm_arn}/kw/collector/enabled"]))
        rule_watch.add_to_role_policy(iam.PolicyStatement(actions=["sqs:SendMessage"], resources=[queue.queue_arn]))

        # Discord buttons (#알림-설정): its own function and API, reads only the three parameters it
        # needs, and touches only the invite rows of kw-bridge (granted below, next to the bridge whose
        # address its invites carry). Discord must get an answer within 3 s.
        # 1024 MB for the CPU share: a cold start must still answer well inside those 3 s.
        interactions = fn("DiscordInteractions", "kwcampus.interactions.handler", 5, memory=1024)
        interactions.add_to_role_policy(iam.PolicyStatement(
            actions=["ssm:GetParameter", "ssm:GetParameters"],
            resources=[f"{ssm_arn}/kw/discord/{name}" for name in ("bot-token", "public-key", "roles")]))
        discord_api = apigw.HttpApi(self, "DiscordApi", api_name="kw-discord", create_default_stage=False)
        discord_api.add_routes(path="/discord/interactions", methods=[apigw.HttpMethod.POST],
                               integration=apigw_int.HttpLambdaIntegration("DiscordInteractionsIntegration",
                                                                           interactions))
        # Shared by every caller, unsigned junk included (rejected for a fraction of a cent each), so
        # it is set well above real click rates; Discord doesn't retry a click that got 429.
        discord_api.add_stage("DiscordDefaultStage", stage_name="$default", auto_deploy=True,
                              throttle=apigw.ThrottleSettings(rate_limit=20, burst_limit=40))

        # campus data: same table and switch as the collector; the switch is the one parameter campus.py reads
        # (not /kw/collector/*, which holds the extraction API keys)
        public.grant_read_write_data(campus)
        campus.add_to_role_policy(iam.PolicyStatement(
            actions=["ssm:GetParameter"], resources=[f"{ssm_arn}/kw/collector/enabled"]))

        # public MCP: read-only on kw-public, its own token list, and one look at an invite row each
        # (a Discord-issued invite is a token too: invites.check)
        public.grant_read_data(public_mcp)
        if invites_ssm:
            public_mcp.add_to_role_policy(iam.PolicyStatement(
                actions=["ssm:GetParameter"], resources=[f"{ssm_arn}/kw/mcp/*"]))
        else:
            public_mcp.add_environment("KW_INVITES_SSM", "0")
        public_mcp.add_to_role_policy(iam.PolicyStatement(
            actions=["dynamodb:GetItem"], resources=[bridge_table.table_arn],
            conditions={"ForAllValues:StringLike": {"dynamodb:LeadingKeys": ["INVITE#*"]}}))
        api = apigw.HttpApi(self, "PublicApi", api_name="kw-public-mcp", create_default_stage=False,
                            default_integration=apigw_int.HttpLambdaIntegration("PublicMcpIntegration", public_mcp))
        api.add_stage("DefaultStage", stage_name="$default", auto_deploy=True,
                      throttle=apigw.ThrottleSettings(rate_limit=2, burst_limit=5))

        # bridge: WebSocket for PC agents, HTTP for OAuth + personal MCP + pages and downloads
        bridge_env = {"KW_BRIDGE_TABLE": bridge_table.table_name}
        bridge_ws = fn("BridgeWs", "kwcampus.bridge.ws.handler", 10, extra_env=bridge_env)
        # Only the rows ws.py touches: the device row (signature check, last_seen) and its CONN# rows, the
        # CONN# lookup row, and SIG# (a signature used once). No queries, no OAuth rows, no results.
        bridge_ws.add_to_role_policy(iam.PolicyStatement(
            actions=["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem"],
            resources=[bridge_table.table_arn],
            conditions={"ForAllValues:StringLike": {"dynamodb:LeadingKeys": ["DEV#*", "CONN#*", "SIG#*"]}}))
        ws_integration = apigw_int.WebSocketLambdaIntegration
        ws_api = apigw.WebSocketApi(
            self, "BridgeWsApi", api_name="kw-bridge-ws",
            connect_route_options=apigw.WebSocketRouteOptions(integration=ws_integration("WsConnect", bridge_ws)),
            disconnect_route_options=apigw.WebSocketRouteOptions(integration=ws_integration("WsDisconnect", bridge_ws)),
            default_route_options=apigw.WebSocketRouteOptions(integration=ws_integration("WsDefault", bridge_ws)),
        )
        ws_stage = apigw.WebSocketStage(self, "BridgeWsStage", web_socket_api=ws_api, stage_name="prod",
                                        auto_deploy=True, throttle=apigw.ThrottleSettings(rate_limit=5, burst_limit=10))
        bridge_api = apigw.HttpApi(self, "BridgeApi", api_name="kw-bridge", create_default_stage=False)
        # Capped, so a flood on the bridge can't take the concurrency the collector and Discord need.
        bridge_app_env = {**web_env, **bridge_env, "KW_APP": "kwcampus.bridge.app:app",
                          "KW_BRIDGE_BASE_URL": bridge_api.api_endpoint}
        if not invites_ssm:
            bridge_app_env["KW_INVITES_SSM"] = "0"
        bridge = fn("Bridge", "run.sh", 30, memory=512, layers=[lwa], concurrency=BRIDGE_CONCURRENCY, extra_env={
            **bridge_app_env, "KW_BRIDGE_WS_URL": ws_stage.url, "KW_BRIDGE_WS_MGMT": ws_stage.callback_url,
        })
        bridge_table.grant_read_write_data(bridge)
        public.grant_read_data(bridge)
        ws_stage.grant_management_api_access(bridge)
        # Only what it reads: the JWT secret and, until invitesSsm=0, the hand-made invite list (invites.TOKENS_PARAM).
        bridge.add_to_role_policy(iam.PolicyStatement(
            actions=["ssm:GetParameter"], resources=[f"{ssm_arn}/kw/bridge/jwt-secret",
                                                     *([f"{ssm_arn}/kw/mcp/tokens"] if invites_ssm else [])]))
        # Discord buttons hand out invites for this bridge: INVITE# rows, the member's DMEMBER# row and the
        # day's DINVITES# count only (invites.issue: one transaction of Updates, authorised per Update).
        interactions.add_environment("KW_BRIDGE_TABLE", bridge_table.table_name)
        interactions.add_environment("KW_BRIDGE_BASE_URL", bridge_api.api_endpoint)
        interactions.add_to_role_policy(iam.PolicyStatement(
            actions=["dynamodb:GetItem", "dynamodb:UpdateItem"], resources=[bridge_table.table_arn],
            conditions={"ForAllValues:StringLike": {"dynamodb:LeadingKeys": ["INVITE#*", "DMEMBER#*", "DINVITES#*"]}}))
        # POST /device/result alone: the same code and app as the bridge, its own concurrency, and only
        # what that route touches. store.put_result fills the RESULT# slot the waiting bridge call opened
        # (UpdateItem, then GetItem to accept a retried identical body); the bridge polls that slot in
        # DynamoDB, so it doesn't matter which function took the post. The app-wide bearer check reads
        # the JWT secret when a request carries an Authorization header (agents send none); without it
        # such a request would answer 500 and trip kw-bridge-5xx.
        bridge_result = fn("BridgeResult", "run.sh", 10, memory=512, layers=[lwa],
                           concurrency=BRIDGE_RESULT_CONCURRENCY, extra_env=bridge_app_env)
        bridge_result.add_to_role_policy(iam.PolicyStatement(
            actions=["dynamodb:GetItem", "dynamodb:UpdateItem"], resources=[bridge_table.table_arn],
            conditions={"ForAllValues:StringLike": {"dynamodb:LeadingKeys": ["RESULT#*"]}}))
        bridge_result.add_to_role_policy(iam.PolicyStatement(
            actions=["ssm:GetParameter"], resources=[f"{ssm_arn}/kw/bridge/jwt-secret"]))
        bridge_integration = apigw_int.HttpLambdaIntegration("BridgeIntegration", bridge)
        result_integration = apigw_int.HttpLambdaIntegration("BridgeResultIntegration", bridge_result)
        bridge_routes = [*bridge_api.add_routes(path="/{proxy+}", methods=[apigw.HttpMethod.ANY],
                                                integration=bridge_integration)]
        for method, path in BRIDGE_ROUTE_LIMITS:
            target = result_integration if (method, path) == BRIDGE_RESULT_ROUTE else bridge_integration
            bridge_routes += bridge_api.add_routes(path=path, methods=[apigw.HttpMethod(method)], integration=target)
        # Account-wide, not per IP (HTTP APIs take no WAF), so one noisy client can use up a bucket for
        # everyone on that route; the per-route buckets above keep it to the route it hits. The limits
        # cap the bill; the budget alarm (credits excluded) and kw-bridge-4xx flag what still gets through.
        bridge_stage = bridge_api.add_stage("BridgeDefaultStage", stage_name="$default", auto_deploy=True,
                                            throttle=apigw.ThrottleSettings(rate_limit=10, burst_limit=20))
        bridge_stage.node.default_child.add_property_override("RouteSettings", {
            f"{method} {path}": {"ThrottlingRateLimit": rate, "ThrottlingBurstLimit": burst}
            for (method, path), (rate, burst) in BRIDGE_ROUTE_LIMITS.items()})
        # RouteSettings may only name routes that exist. Without this CloudFormation is free to update
        # the stage before it creates a newly listed route, and the deploy fails and rolls back.
        bridge_stage.node.add_dependency(*bridge_routes)

        # schedules
        schedule_role = iam.Role(self, "ScheduleRole", assumed_by=iam.ServicePrincipal("scheduler.amazonaws.com"))
        collector.grant_invoke(schedule_role)
        campus.grant_invoke(schedule_role)
        reminders.grant_invoke(schedule_role)
        ops_digest.grant_invoke(schedule_role)
        rule_watch.grant_invoke(schedule_role)
        for construct_id, name, expression, target in (("CampusSchedule", "kw-campus-tick", CAMPUS_SCHEDULE, campus),
                                                       ("RemindSchedule", "kw-remind-tick", REMIND_SCHEDULE, reminders),
                                                       ("OpsDigestSchedule", "kw-ops-digest", OPS_DIGEST_SCHEDULE,
                                                        ops_digest),
                                                       ("RuleWatchSchedule", "kw-rule-watch", RULE_WATCH_SCHEDULE,
                                                        rule_watch)):
            scheduler.CfnSchedule(
                self, construct_id,
                name=name,
                schedule_expression=expression,
                schedule_expression_timezone="Asia/Seoul",
                flexible_time_window=scheduler.CfnSchedule.FlexibleTimeWindowProperty(mode="OFF"),
                target=scheduler.CfnSchedule.TargetProperty(
                    arn=target.function_arn,
                    role_arn=schedule_role.role_arn,
                    retry_policy=scheduler.CfnSchedule.RetryPolicyProperty(
                        maximum_retry_attempts=1 if target is reminders else 0),
                ),
            )
        collector_runs = {"CollectSchedule": ("kw-collector-tick", COLLECT_SCHEDULE, None),
                          **{k: (name, expr, None) for k, (name, expr) in EXTRA_COLLECT_SCHEDULES.items()},
                          "CollectPagesSchedule": ("kw-collector-pages", PAGES_SCHEDULE, '{"phase": "pages"}'),
                          "CollectSweepSchedule": ("kw-collector-sweep", SWEEP_SCHEDULE, '{"phase": "sweep"}'),
                          **{k: (name, expr, '{"phase": "archive"}') for k, (name, expr) in ARCHIVE_SCHEDULES.items()}}
        for construct_id, (name, expression, payload) in collector_runs.items():
            scheduler.CfnSchedule(
                self, construct_id,
                name=name,
                schedule_expression=expression,
                schedule_expression_timezone="Asia/Seoul",
                flexible_time_window=scheduler.CfnSchedule.FlexibleTimeWindowProperty(mode="OFF"),
                target=scheduler.CfnSchedule.TargetProperty(
                    arn=collector.function_arn,
                    role_arn=schedule_role.role_arn,
                    input=payload,
                    retry_policy=scheduler.CfnSchedule.RetryPolicyProperty(maximum_retry_attempts=0),
                ),
            )

        # alarms
        topic = sns.Topic(self, "Alarms", topic_name="kw-alarms")
        if alarm_email:
            topic.add_subscription(subs.EmailSubscription(alarm_email))
        topic.add_subscription(subs.LambdaSubscription(ops_alarm))  # every kw-* alarm to #운영
        action = cw_actions.SnsAction(topic)
        alarms: list[cw.Alarm] = []  # every kw-* alarm, for the dashboard's status widget

        def alarm(name: str, metric: cw.IMetric, threshold: float = 1, notify: bool = True) -> None:
            a = cw.Alarm(
                self, name,
                alarm_name=f"kw-{name}",
                metric=metric,
                threshold=threshold,
                evaluation_periods=1,
                comparison_operator=cw.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
                treat_missing_data=cw.TreatMissingData.NOT_BREACHING,
            )
            if notify:
                a.add_alarm_action(action)
            alarms.append(a)

        five_min = cdk.Duration.minutes(5)
        for f in (collector, dispatcher, sender, interactions, campus, public_mcp, bridge, bridge_result, bridge_ws,
                  reminders):
            alarm(f"{f.node.id.lower()}-errors", f.metric_errors(period=five_min))
        # Not the collector: it runs one at a time on purpose, a held-back run is retried by Lambda for 5 minutes,
        # and kw-collector-heartbeat tells when the list runs really stop.
        for f in (bridge, bridge_result, interactions):
            alarm(f"{f.node.id.lower()}-throttles", f.metric_throttles(period=five_min))
        # the #운영 functions: a digest or a watch run that failed (the digest then never arrives)
        for f in (ops_digest, rule_watch):
            alarm(f"{f.node.id.lower()}-errors", f.metric_errors(period=five_min))
        # The alarm forwarder failing must not publish to kw-alarms (it would call itself again): no action. Its
        # firings still reach #운영 in the next morning's digest (DescribeAlarmHistory, kw-opsalarm-errors).
        alarm("opsalarm-errors", ops_alarm.metric_errors(period=five_min), notify=False)
        # 5xx answers that never raise in the function (adapter or integration failures, timeouts)
        for name, http_api in (("bridge", bridge_api), ("public-api", api), ("discord-api", discord_api)):
            alarm(f"{name}-5xx", http_api.metric_server_error(period=five_min), threshold=3)
        # 4xx on the bridge, 429 throttling included: a flood (or a client stuck in a retry loop) that the
        # route limits are holding off. Real use stays far below this: a few 401s as connectors refresh,
        # an occasional 409 when an agent re-posts a result.
        alarm("bridge-4xx", bridge_api.metric_client_error(period=five_min), threshold=BRIDGE_4XX_ALARM)
        alarm("stream-dlq", stream_dlq.metric_approximate_number_of_messages_visible(period=five_min))
        # Security events the bridge logs (obs.log): a reused refresh token (a stolen one, or a
        # client bug), a burst of bad device signatures, approvals posted from another site.
        is_event = lambda event: logs.FilterPattern.string_value("$.event", "=", event)
        security_events = (
            ("refresh-reuse", "RefreshReuseRevoked", is_event("refresh_reuse_revoked"), 1),
            ("device-signature-refused", "DeviceSignatureRefused", is_event("device_signature_refused"), 20),
            ("approve-cross-site", "ApproveCrossSite",
             logs.FilterPattern.all(is_event("approve_refused"),
                                    logs.FilterPattern.string_value("$.reason", "=", "cross_site")), 3),
        )
        for name, metric_name, pattern, threshold in security_events:
            logs.MetricFilter(self, f"{metric_name}Filter", log_group=bridge.log_group,
                              metric_namespace="KwCampus", metric_name=metric_name, metric_value="1",
                              filter_pattern=pattern)
            alarm(f"bridge-{name}", cw.Metric(namespace="KwCampus", metric_name=metric_name,
                                             statistic="Sum", period=five_min), threshold=threshold)
        # WebSocket $connect refusals log in the WebSocket function's own group (ws.py logs
        # ws_connect_denied with signing.py's reason). A forged or replayed signature counts toward the
        # same alarm; a wrong PC clock (stale_timestamp) or an unlinked PC (unknown_device) does not.
        logs.MetricFilter(self, "DeviceSignatureRefusedWsFilter", log_group=bridge_ws.log_group,
                          metric_namespace="KwCampus", metric_name="DeviceSignatureRefused", metric_value="1",
                          filter_pattern=logs.FilterPattern.all(
                              is_event("ws_connect_denied"),
                              logs.FilterPattern.any(*(logs.FilterPattern.string_value("$.reason", "=", reason)
                                                       for reason in ("bad_signature", "replayed")))))
        # Agent requests that timed out or ended some other unexpected way (the bridge app's own
        # counters, KwCampus namespace, no dimensions): PCs that stopped answering, or a release that
        # broke the agent protocol.
        for name, metric_name in (("agent-timeouts", "AgentOutcomeTimeout"),
                                  ("agent-unexpected", "AgentOutcomeUnexpected")):
            alarm(f"bridge-{name}", cw.Metric(namespace="KwCampus", metric_name=metric_name, statistic="Sum",
                                             period=cdk.Duration.minutes(15)), threshold=5)
        # Devices whose breaker is open (two agent timeouts in a row): requests answered at once instead of
        # waiting. A few are normal (a PC asleep with its socket up); many mean PCs or KLAS stopped answering.
        alarm("bridge-agent-breaker", cw.Metric(namespace="KwCampus", metric_name="AgentOutcomeBreaker",
                                                statistic="Sum", period=cdk.Duration.minutes(15)), threshold=10)
        # Requests the bridge app cut at its own deadline (BridgeDeadline, bridge/requestlog.py REQUEST_DEADLINE_S):
        # a stuck tool or a slow DynamoDB, before the 30 s Lambda timeout would kill the runtime.
        alarm("bridge-deadline", cw.Metric(namespace="KwCampus", metric_name="BridgeDeadline", statistic="Sum",
                                           period=five_min), threshold=3)
        if alarm_email:
            # Credits and refunds left out: with them counted, the alarm stays quiet while credits last.
            budgets.CfnBudget(self, "MonthlyBudget", budget=budgets.CfnBudget.BudgetDataProperty(
                budget_name="kw-campus-monthly", budget_type="COST", time_unit="MONTHLY",
                budget_limit=budgets.CfnBudget.SpendProperty(amount=MONTHLY_BUDGET_USD, unit="USD"),
                cost_types=budgets.CfnBudget.CostTypesProperty(include_credit=False, include_refund=False)),
                notifications_with_subscribers=[
                    budgets.CfnBudget.NotificationWithSubscribersProperty(
                        notification=budgets.CfnBudget.NotificationProperty(
                            notification_type=kind, comparison_operator="GREATER_THAN", threshold=percent,
                            threshold_type="PERCENTAGE"),
                        subscribers=[budgets.CfnBudget.SubscriberProperty(subscription_type="EMAIL",
                                                                          address=alarm_email)])
                    for kind, percent in (("ACTUAL", 80), ("FORECASTED", 100))])
        # hard blocks only (403, 429, a challenge page); transient failures go to NeedsHuman after 6 in a row
        alarm("collector-blocked", cw.Metric(namespace="KwCampus", metric_name="Blocked",
                                             statistic="Sum", period=cdk.Duration.minutes(20)))
        # every run that skips a switched-off origin counts, so this stays in ALARM until a human
        # re-enables it (scripts/collector_admin.py reenable)
        alarm("collector-origin-disabled", cw.Metric(namespace="KwCampus", metric_name="OriginDisabled",
                                                     statistic="Sum", period=cdk.Duration.hours(1)))
        # a switched-off source, a robots.txt Disallow, or six transient failures in a row
        alarm("collector-needs-human", cw.Metric(namespace="KwCampus", metric_name="NeedsHuman",
                                                 statistic="Sum", period=cdk.Duration.hours(1)))
        # one board's own failures (404, a redirect, a changed page) back off that board only
        alarm("collector-source-failed", cw.Metric(namespace="KwCampus", metric_name="SourceFailed",
                                                   statistic="Sum", period=cdk.Duration.hours(6)), threshold=3)
        # a board's highest post number went down: its newest post was deleted, or it renumbered
        alarm("collector-uid-regressed", cw.Metric(namespace="KwCampus", metric_name="UidRegressed",
                                                   statistic="Sum", period=cdk.Duration.hours(6)))
        # main-board rows with a 분류 the parser doesn't know (a new category): not stored until handled
        alarm("collector-row-issues", cw.Metric(namespace="KwCampus", metric_name="RowIssues",
                                                statistic="Sum", period=cdk.Duration.hours(3)))
        # a board that answers but parses to nothing: its layout changed, or a block page we don't recognise
        alarm("collector-parse-empty", cw.Metric(namespace="KwCampus", metric_name="ParseEmpty",
                                                 statistic="Sum", period=cdk.Duration.hours(3)), threshold=3)
        # notice pages the model couldn't read (model errors, broken answers, a board's page layout changed)
        alarm("collector-extract-failed", cw.Metric(namespace="KwCampus", metric_name="ExtractFail",
                                                    statistic="Sum", period=cdk.Duration.hours(6)), threshold=3)
        # no model key works (the chosen provider's and the fallback's both missing, refused or out of credit): notices
        # are still collected and announced, only their facts wait. Not urgent, and it would fire again every day
        # until a key is replaced: no mail, no #운영 line of its own; the morning digest counts it (opsdigest.py).
        alarm("collector-extract-auth", cw.Metric(namespace="KwCampus", metric_name="ExtractAuthFail",
                                                  statistic="Sum", period=cdk.Duration.hours(1)), notify=False)
        # a collector failure the handler swallows so the other boards still run (main_error, <board>_error):
        # Lambda Errors stays 0 for those, so they count here
        alarm("collector-code-error", cw.Metric(namespace="KwCampus", metric_name="CollectorCodeError",
                                                statistic="Sum", period=cdk.Duration.hours(1)))
        # Heartbeat: the main board was asked at least once an hour on weekdays 09-19 KST (Fetched counts every
        # list request, blocked ones too). CloudWatch can't schedule an alarm, so metric math does it: HOUR() and
        # DAY() give a value for every hour even when Fetched has none (UTC; KST 09:00-18:59 is UTC 00-09, same
        # weekday), outside those hours the series is 1, inside it is Fetched (0 when missing: IF's rule for a
        # missing value). Two such hours in a row → ALARM. It also fires while the kill switch is off on purpose.
        fetched = cw.Metric(namespace="KwCampus", metric_name="Fetched", statistic="Sum", period=cdk.Duration.hours(1))
        heartbeat = cw.MathExpression(expression="IF(DAY(m) <= 5 AND HOUR(m) <= 9, m, 1)", using_metrics={"m": fetched},
                                      period=cdk.Duration.hours(1), label="weekday daytime list requests")
        heartbeat_alarm = cw.Alarm(self, "collector-heartbeat", alarm_name="kw-collector-heartbeat", metric=heartbeat,
                                   threshold=1, evaluation_periods=2, datapoints_to_alarm=2,
                                   comparison_operator=cw.ComparisonOperator.LESS_THAN_THRESHOLD,
                                   treat_missing_data=cw.TreatMissingData.NOT_BREACHING)
        heartbeat_alarm.add_alarm_action(action)
        alarms.append(heartbeat_alarm)
        # the cafeteria or calendar page answered but parsed to nothing (campus.py: its layout changed)
        alarm("campus-parse-empty", cw.Metric(namespace="KwCampus", metric_name="CampusParseEmpty",
                                              statistic="Sum", period=cdk.Duration.hours(1)))
        alarm("discord-dlq", dlq.metric_approximate_number_of_messages_visible(period=five_min))
        # buttons that couldn't change a role (bot role dragged below the subscription roles, token gone)
        alarm("discord-buttons-failed", cw.Metric(namespace="KwCampus", metric_name="InteractionFailed",
                                                  statistic="Sum", period=cdk.Duration.hours(1)), threshold=3)

        # One dashboard "kw-campus", inside CloudWatch's free tier (3 dashboards of up to 50 metrics each;
        # tests/test_stack.py keeps this one under 50).
        hour, day = cdk.Duration.hours(1), cdk.Duration.days(1)

        def kw(period: cdk.Duration, *names: str) -> list[cw.IMetric]:
            return [cw.Metric(namespace="KwCampus", metric_name=n, statistic="Sum", period=period, label=n)
                    for n in names]

        def graph(title: str, metrics: list[cw.IMetric], width: int = 8) -> cw.GraphWidget:
            return cw.GraphWidget(title=title, left=metrics, width=width, height=6)

        def errors(f: lambda_.Function) -> cw.IMetric:
            return f.metric_errors(period=hour, label=f"kw-{f.node.id.lower()} Errors")

        dashboard = cw.Dashboard(self, "Dashboard", dashboard_name="kw-campus")
        dashboard.add_widgets(cw.TextWidget(markdown="## Bridge", width=24, height=1))
        dashboard.add_widgets(
            graph("kw-bridge Lambda", [bridge.metric_invocations(period=five_min, label="Invocations"),
                                       bridge.metric_errors(period=five_min, label="Errors"),
                                       bridge.metric("ConcurrentExecutions", statistic="Maximum", period=five_min,
                                                     label="ConcurrentExecutions")]),
            graph("kw-bridge Duration", [bridge.metric_duration(statistic=s, period=five_min, label=s)
                                         for s in ("p50", "p99", "Maximum")]),
            graph("kw-bridge API", [bridge_api.metric_count(period=five_min, label="Count"),
                                    bridge_api.metric_client_error(period=five_min, label="4xx"),
                                    bridge_api.metric_server_error(period=five_min, label="5xx")]),
        )
        dashboard.add_widgets(
            graph("kw-bridge API Latency p99", [bridge_api.metric_latency(statistic="p99", period=five_min,
                                                                          label="Latency p99")]),
            graph("Agent outcomes · BridgeDeadline", kw(five_min, "AgentOutcomeOk", "AgentOutcomeTimeout",
                                                         "AgentOutcomeOffline", "AgentOutcomeBreaker",
                                                         "BridgeDeadline"), width=16),
        )
        dashboard.add_widgets(cw.TextWidget(markdown="## 수집·읽기", width=24, height=1))
        dashboard.add_widgets(
            graph("수집", kw(hour, "Fetched", "DeptFetched", "Inserted", "CollectorCodeError", "CampusParseEmpty")),
            graph("추출", kw(hour, "ExtractOk", "ExtractFail", "ExtractSkippedCap")),
            graph("본문 읽기", kw(hour, "ReadComplete", "ReadBodyOnly", "ReadPartial", "ReadFailed")),
        )
        dashboard.add_widgets(cw.TextWidget(markdown="## Discord·리마인더", width=24, height=1))
        dashboard.add_widgets(
            graph("Discord", kw(hour, "DiscordPosted", "DiscordEditNotes", "DiscordReminders",
                                "RemindSkippedUnsure")),
            graph("kw-discord 큐", [queue.metric_approximate_number_of_messages_visible(period=five_min,
                                                                                     label="kw-discord"),
                                   dlq.metric_approximate_number_of_messages_visible(period=five_min,
                                                                                   label="kw-discord-dlq")]),
            graph("Lambda Errors", [errors(sender), errors(dispatcher)]),
        )
        dashboard.add_widgets(cw.TextWidget(markdown="## 알람·공지 읽기 품질", width=24, height=1))
        dashboard.add_widgets(
            cw.AlarmStatusWidget(title="kw-* 알람", alarms=alarms, width=16, height=8,
                                 sort_by=cw.AlarmStatusWidgetSortBy.STATE_UPDATED_TIMESTAMP),
            graph("공지 읽기 품질", kw(day, "DeadlineKindDowngraded", "DeadlineUngrounded", "FactsConflict")),
        )

        cdk.CfnOutput(self, "PublicTableName", value=public.table_name)
        cdk.CfnOutput(self, "DiscordQueueUrl", value=queue.queue_url)
        cdk.CfnOutput(self, "PublicApiUrl", value=api.api_endpoint)
        cdk.CfnOutput(self, "BridgeUrl", value=bridge_api.api_endpoint)
        cdk.CfnOutput(self, "BridgeWsUrl", value=ws_stage.url)
        # Developer Portal → General Information → Interactions Endpoint URL
        cdk.CfnOutput(self, "DiscordInteractionsUrl", value=f"{discord_api.api_endpoint}/discord/interactions")
