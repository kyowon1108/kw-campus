# 운영과 배포

[README](../README.md)로 돌아가기

## Discord 알림: 수정 공지·구독 역할·읽기 전용 채널

- **확인 시각**: 수집은 평일 09:00~18:40에 20분마다, 그리고 평일 21:00에 돕니다. 밤과 주말에 올라온 공지는 다음 확인 때 올라갑니다. 그래서 22:00~08:00 무음 규칙은 지금 일정에서는 쓰이지 않고, SQS 재시도가 늦게 도착했을 때만 의미가 있습니다. #알림-설정의 안내 문구(`interactions.MENU_CONTENT`)도 이 시각을 적어 두었으니 일정을 바꾸면 같이 고칩니다.
- **메시지 모양**: 새 공지는 임베드 하나로 올립니다(`embeds.render`, 모양은 `src/kwcampus/embeds.py`, 보내기는 `discord.py`). 제목을 누르면 공지로 가고, 색은 주제별입니다(`embeds.COLORS`: 학사 파랑, 장학 초록, 취업 보라, 국제 청록, 일반 회청색, 단과대·학과 분홍, 긴급 빨강). 페이지에서 읽은 대상·신청이 있으면 설명에, 부서·게시일·수정일·마감은 칸에, 분류는 아래쪽에 `학사 · 광운대 공지`로 씁니다. 멘션은 임베드가 아니라 메시지 글에만 넣습니다(임베드는 알림이 안 갑니다). 총학생회 포스터는 공지 줄에 Supabase 주소(`thumb`, `notice_assets.thumbnail_ok`)가 있을 때만 썸네일로 붙입니다. 학교 서버 이미지는 Discord가 볼 때마다 학교 서버에서 받아 가서 서버별 하루 한도 밖의 요청이 되므로 쓰지 않습니다. 답글(수정 알림·마감 알림)과 #운영 메시지는 지금처럼 글로만 올립니다.
  - 학교가 제목을 바꾸면 임베드가 주황색이 되고 아래쪽에 `수정됨 11/6`이 붙습니다(`kw-delivery`의 `edited_on`). 뒤에 조용히 고쳐도 이 상태는 남습니다.
  - 공지를 올린 뒤 페이지를 읽어 대상·신청·마감이 생기거나 바뀌면, 올린 지 14일 안의 메시지만 조용히 다시 그립니다(답글·멘션·주황색 없음). 14일이 지난 메시지는 그대로 둡니다. 아직 올라가는 중인 공지(기록은 잡혔는데 메시지 ID가 없음)에 온 수정 작업은 버리지 않고 SQS로 돌려보내 메시지가 생긴 뒤 다시 합니다. 제목 수정과 동시에 다시 그려도 주황색이 지워지지 않습니다(제목 수정은 `edited_on`을 PATCH 전에 적고, 조용한 수정은 PATCH 뒤 기록을 다시 읽어 필요하면 한 번 더 고칩니다).
  - 신청마감이 모두 지나면 다음 평일 아침(reminders, 월요일은 금요일 이후 것)에 임베드를 회색으로 바꾸고 `마감됨`을 붙입니다(`closed_on`과 그 마감 `closed_at`). 학교가 마감을 늦추면 다음 수정 때 원래 색으로 돌아가고 두 값을 지웁니다. 새 마감이 지나면 그 마감의 close 작업이 다시 회색으로 바꿉니다(같은 마감의 close만 `already_closed`).
  - 임베드 전에 글로 올린 메시지는 다음 수정 때 임베드로 바뀝니다(글을 비우고 링크 미리보기 끄기 플래그를 풉니다).
- **수정 공지**: 이미 알린 공지의 제목·수정일·분류가 바뀌면 원래 메시지를 고칩니다. 메시지는 처음 올린 채널에서 찾습니다(분류가 바뀌어 채널이 달라져도). 학교가 제목을 바꿨고 올린 지 30분이 넘었으면 `✏️ 수정됨 · <수정일>` 답글을 링크와 함께 답니다. 수정일이 없는 게시판은 바뀐 걸 본 날짜를 씁니다. 답글은 공지 하나에 한국 시간 하루 한 번까지이고, `kw-delivery`의 `reply_day`로 셉니다.
  - 조용히 고치는 경우(답글 없음): 수정일만 바뀜(오타·첨부 교체에도 수정일이 바뀌어, 2026년 11월 답글 62개 중 46개가 이 경우였습니다), 분류만 바뀜, 또는 우리 쪽 가림·정규화 규칙(`norm_v`)이 바뀌고 학교 수정일은 그대로.
  - 재게시: 학과 게시판이 같은 글 번호에 새 제목과 30일 넘게 뒤의 등록일을 붙이면 새 글로 봅니다. 전에 알린 적이 있으면 그 메시지를 고치고, 없으면 새로 올립니다.
  - 누가 원래 메시지를 지웠으면 다시 만들지 않습니다. 같은 작업이 SQS에서 두 번 와도 한 번만 올리고(90초 안의 다른 시도는 건드리지 않고, 메시지마다 nonce), 답글을 올린 뒤 응답을 못 받고 죽은 시도는 채널의 최근 메시지에서 그 답글을 찾아 다시 올리지 않습니다. Discord가 429를 주면 그 배치의 나머지는 SQS가 다시 줄 때까지 보내지 않습니다.
- **구독 역할**: 주제마다 역할 하나(`긴급 알림`, `학사 알림`, `장학 알림`, `취업 알림`, `국제 알림`, `일반 공지 알림`, 단과대 9개, 목록과 이름은 `topics.TOPICS` 한 곳). #알림-설정의 버튼을 누르면 그 역할이 켜지거나 꺼지고, 누른 사람에게만 보이는 답이 옵니다. 새 공지는 자기 주제 역할만 멘션합니다(`allowed_mentions`에 그 역할만, @everyone·@here 없음). 같은 역할은 30분에 한 번만 멘션합니다(학과 사이트 다섯 곳에 같은 취업박람회 글이 올라오는 경우). 공지를 고쳐도 다시 울리지 않습니다.
- **긴급**: 학교 전체 공지(메인 게시판, 취업게시판)의 제목에 휴강·결강·휴교·강의실/시험 장소 변경·비대면 전환·출입 통제·폐쇄·정전·단수·시스템 장애·운행 중단 같은 말이 있으면(`routing.is_urgent`) `긴급 알림`도 멘션합니다. 긴급은 30분 제한 없이 매번 울립니다. 학과 게시판의 과목 휴강·강의실 변경은 그 단과대 역할만 멘션합니다. 모집·신청·제출·계획서·교원용·연휴·개교기념일·정기점검이 든 제목과 출입국·장애인·내부통제·출입통제시스템 같은 비슷한 말은 뺍니다.
- **이름이 들어갈 수 있는 제목**: 제목의 연락처·학번·사람 이름은 저장 전에 가리지만(redaction v3) 모든 이름을 잡는 규칙은 없습니다. 그래서 학과 게시판·피드의 수상·명단·합격·부고·조의·당선·선발 결과·축하·학위논문·공개발표·심사·졸업생·인터뷰·입상·우승·○○상 글과, 어느 게시판이든 명단·수상·합격 제목에 아직 전체 이름처럼 보이는 말이 남은 제목(`redaction.may_name_someone`), `홍*동`·`김○○`처럼 가린 이름이 보이는 제목은 Discord에 `새 글이 올라왔어요. 제목은 링크를 눌러 확인해 주세요.`라는 제목과 링크, 분류·게시일만 멘션 없이 올립니다(대상·신청·마감·부서·썸네일 없음, `routing.name_risk`).
- **버튼 처리**: `kw-discordinteractions` Lambda(`POST /discord/interactions`, API `kw-discord`). Discord 서명(Ed25519)을 확인하고, 버튼 ID에 맞는 역할을 `/kw/discord/roles`에서만 찾아 그 역할 하나만 붙이거나 뗍니다. 요청에 든 역할 ID는 쓰지 않습니다. 서명 시각이 60초보다 오래되었거나 숫자 12자리를 넘는 요청은 거절합니다. 이 함수는 SSM 세 값(`bot-token`, `public-key`, `roles`)을 한 번에 읽고 테이블 권한은 없습니다. 아직 역할이 없는 주제 버튼은 역할 목록을 한 번 더 읽어 보고, 그래도 없으면 "준비 중"이라고 답합니다. 역할을 못 바꾼 클릭이 한 시간에 3번이면 `kw-discord-buttons-failed` 알람이 옵니다(봇 역할이 구독 역할 아래로 내려갔을 때, setup 순서가 틀렸을 때 등). 공개키가 없다는 결과는 캐시하지 않아서, 넣은 즉시 포털 저장이 됩니다.
- **읽기 전용 채널**: 공지 채널, #알림-설정, #학과-공지는 @everyone에게 기록 보기를 허용하고 메시지·스레드 만들기·스레드 메시지를 막습니다. 보기 권한은 건드리지 않아서 숨긴 채널·분류는 숨긴 채로 남습니다. 봇에는 그 채널에서 보기·보내기·링크 첨부·기록 보기와 역할 멘션만 줍니다.

### 서버 설정 (`scripts/discord_setup.py`)

인자 없이 돌리면 계획만 보여 주고 아무것도 바꾸지 않습니다. `--apply`를 붙여야 실제로 만듭니다. 몇 번을 돌려도 없는 것만 만들고 다른 것만 고칩니다.
- 채널에 원래 있던 다른 권한 설정은 그대로 둡니다. 새로 만드는 채널은 #학교-공지가 있는 분류의 권한을 물려받고, 같은 이름의 채널은 그 분류 안에 있을 때만 씁니다.
- 손으로 넣은 `department` 채널도 플래그 없이 늘 읽기 전용·봇 멘션 허용을 맞춥니다. 서버에 없는 ID면 경고합니다.
- 멈추는 경우(아무것도 바꾸지 않음): 봇에 관리자 권한이 있을 때(exit 2), 같은 이름의 기존 역할에 권한이 있거나 연동 역할이거나 봇 역할보다 위에 있을 때(exit 1).
- 고치는 경우: 기존 구독 역할이 '누구나 멘션 가능'이면 끄고, `topics.TOPICS`에서 이름이 바뀌었으면(2028년 단과대 개편 등) 이름만 바꿉니다. #알림-설정의 채널 주제 문구가 다르면 고칩니다. #학과-공지의 주제는 `--department-channel`을 붙여 돌릴 때만 고칩니다(플래그 없이는 권한만 맞춤).
- 알려 주는 것: 봇 역할의 위험한 권한(추방·차단·서버 관리·메시지 관리·웹후크 등, 이름 없는 비트는 16진수), @everyone의 '모든 역할 멘션', 서버 기본 알림이 '모든 메시지'인지.
- 역할 목록(`/kw/discord/roles`)은 버튼 메시지를 고치기 전에 씁니다. SSM 쓰기가 실패하면 그대로 실행할 `aws ssm put-parameter` 명령을 보여 주고 exit 1로 끝납니다(값에 비밀은 없음).
- 실행하는 AWS 자격 증명에는 `/kw/discord/bot-token` 읽기(GetParameter, 복호화)와 `/kw/discord/roles`·`/kw/discord/channels` 쓰기(PutParameter)가 둘 다 있어야 합니다. 아래 '배포 권한'의 두 권한 세트 중 하나만으로는 끝까지 못 돕니다. 루트나 두 권한을 다 가진 프로필로 돌리거나, 쓰기 단계에서 출력된 명령을 쓰기 권한 프로필로 실행합니다.

```bash
uv run --with 'botocore[crt]' python scripts/discord_setup.py --department-channel           # 계획만
uv run --with 'botocore[crt]' python scripts/discord_setup.py --department-channel --apply   # 적용
```

`--apply`가 하는 일: 구독 역할 만들기(권한 없음, 멤버는 멘션 불가) → #알림-설정 만들기(`--department-channel`이면 #학과-공지도) → 채널 권한 설정 → #운영 권한 맞추기(아래 '운영 채널') → SSM `/kw/discord/roles` 쓰기 → 버튼 메시지 올리기/고치기(새 메시지면 그 ID를 다시 씀) → `--department-channel`이면 `/kw/discord/channels`에 `department` 추가, #운영을 찾았으면 `ops` 추가 → `/제보`·`/설치`와 운영자용 `/초대회수`·`/초대현황` 등록. `--region`의 기본값은 `ap-northeast-2`입니다.

처음 켤 때 순서:
1. `cdk deploy` 뒤 출력 `DiscordInteractionsUrl`을 확인합니다.
2. 공개키를 SSM에 넣습니다. Discord 개발자 포털 → 앱 → General Information → Public Key를 복사한 뒤 터미널에서 직접 실행합니다.
   ```bash
   aws ssm put-parameter --region ap-northeast-2 --name /kw/discord/public-key --type String --overwrite --value "$(pbpaste)" && pbcopy < /dev/null
   ```
3. 개발자 포털 → General Information → Interactions Endpoint URL에 1번 주소를 넣고 저장합니다. Discord가 바로 서명 확인 요청을 보내므로 2번이 먼저 되어 있어야 저장됩니다. 버튼 메시지보다 먼저 해 두어야 처음 누른 버튼이 실패하지 않습니다.
4. 서버 설정 → 역할 → 봇 역할(KW Campus)에 `역할 관리`와 `채널 관리`를 켭니다. 봇 역할이 구독 역할보다 위에 있어야 합니다(새로 만드는 역할은 맨 아래에 생김). 관리자 권한은 주지 않습니다.
5. 계획을 보고 `--apply`로 적용합니다.
6. 적용이 끝나면 봇 역할에서 `채널 관리`를 끕니다. 봇 역할에 남길 권한은 채널 보기·메시지 보내기·링크 첨부·메시지 기록 보기·역할 관리(권한 값 268520448)입니다.

`topics.TOPICS`에 주제를 더하거나 키를 바꾼 뒤에는 `cdk deploy`를 먼저 하고 `--apply`를 돌립니다. 순서가 바뀌면 새 버튼 메시지가 먼저 올라가고, 아직 예전 목록을 쓰는 `kw-discordinteractions`는 그 버튼에 "이 버튼은 이제 쓰지 않습니다"라고만 답합니다. 이 답은 `InteractionFailed`에 세지 않아 `kw-discord-buttons-failed` 알람도 울리지 않습니다.

서버 설정 → 개요 → 기본 알림 설정은 '@멘션만'으로 둡니다. '모든 메시지'면 멤버가 공지와 수정 답글마다 알림을 받아 구독 역할이 의미가 없습니다. 학사·장학·긴급을 기본으로 켜 두려면 봇이 붙이지 말고 Discord 온보딩 질문에서 미리 골라 둡니다.

@everyone 역할에 `@everyone, @here, 모든 역할 멘션하기`가 켜져 있으면 멤버 누구나 구독 역할을 멘션해 구독자 전원을 부를 수 있습니다. 끄는 것을 권합니다. 봇은 공지 채널에서 따로 허용받아 영향이 없습니다. 끄는 건 `--apply` 뒤에 합니다. 봇은 자기에게 있는 권한만 채널에 줄 수 있어서, 먼저 끄면 공지 채널의 봇 멘션 허용을 설정하지 못합니다.

## 운영 채널

운영 분류 안의 비공개 채널 #운영에 세 가지가 올라옵니다. `discord_setup.py --apply`가 이 채널을 이름으로 찾아 봇에 보기·보내기·링크 첨부·기록 보기를 주고, @everyone에게는 숨긴 채로 두고, ID를 `/kw/discord/channels`의 `ops`에 씁니다. 채널을 만들지는 않습니다. 세 함수 모두 Discord 큐에 `ops` 작업을 넣고 sender가 #운영에만 올립니다(멘션 없음).

- **아침 점검** (`kw-opsdigest`, 평일 08:40): 전날(월요일에는 금~일)을 숫자로만 보여 줍니다. 공지 제목·멤버·초대 코드는 넣지 않고, 이름은 게시판·서버·알람 이름만 씁니다.
  - 괜찮으면 한 줄: `✅ 어제 이상 없음 · 새 공지 12 · 초대 3`
  - 아니면 `⚠️ 어제 확인할 게 있어요` 아래에 게시판(꺼짐·잠시 멈춤·한동안 새 글 없음·새 공지), 공지 읽기(완료·실패·한도로 미룸), 디스코드(대기·실패·재시도), 초대(그 기간·전체), 알람. 못 읽은 항목은 `확인 못 함`.
  - 알람 줄은 그 기간에 ALARM으로 바뀐 `kw-*` 알람과 횟수입니다(`DescribeAlarmHistory`, 기간 시작 뒤에 상태가 바뀐 알람(`StateUpdatedTimestamp`)만 묻습니다): `- 알람: kw-bridge-5xx 14번, kw-bridge-errors 12번`. 08:40에 이미 OK로 돌아온 알람도 셉니다. 기간 안에 새로 울리진 않았지만 아직 ALARM인 알람은 `계속`으로 붙습니다. 없으면 `없음`.
  - ⚠️가 붙는 경우: 서버·게시판 꺼짐이나 잠시 멈춤, 공지 읽기 실패, 디스코드 DLQ나 대기 20개 이상, 기간 안에 울린 알람, 읽기가 나빠졌을 때(그 기간에 못 읽고 만료된 공지 3개 이상, 또는 읽기 큐의 가장 오래된 줄이 7일 이상), 못 읽은 항목. 만료 1~2개는 서버 하루 한도가 찼을 때 생기는 일이라 ✅ 아래 `읽기:` 줄에 숫자로만 보입니다.
  - '한동안 새 글 없음'은 메인 게시판 3일, 취업게시판 7일, 나머지 21일 기준이고 FAQ는 보지 않습니다.
- **제보** (`/제보`, 제보하기 버튼): 적은 내용과 제보한 사람(멘션)이 #운영에 메시지로 올라옵니다. 서버에는 저장하지 않습니다. /privacy에 적은 대로 올라온 지 1년이 지난 제보 메시지는 운영자가 지웁니다(학기 초에 한 번 #운영에서 1년 넘은 `📝 새 제보`를 찾아 지움).
- **알람** (`kw-opsalarm`, `opsalarm.handler`, 알람이 울릴 때): SNS `kw-alarms`를 구독해서 `kw-*` 알람이 ALARM으로 바뀌면 바로 한 줄을 올립니다. `🚨 kw-bridge-5xx 알람이 울렸어요 (5분에 12건, 기준 3)`. OK로 돌아오거나 INSUFFICIENT_DATA로 바뀐 건 올리지 않습니다.
  - 같은 알람은 6시간에 한 번만 올립니다. 그 사이에 또 울린 횟수는 kw-public `MARK#alarm/<알람 이름>`에 세어 두었다가 다음 줄에 붙입니다: `· 지난 알림 뒤 6시간 동안 14번 더`. 같은 알림이 두 번 와도 한 번만 셉니다(알람의 상태 변경 시각으로 구분). 늦게 도착한 예전 알림(상태 변경 시각이 마지막으로 본 것과 같거나 이른 것, 시각으로 비교)은 세지도 올리지도 않습니다. 사유의 첫 값이 숫자가 아니면 `N건` 부분만 빼고 올립니다.
  - 이 함수가 실패해서 울리는 `kw-opsalarm-errors`는 `kw-alarms`에 보내지 않습니다(자기 자신을 다시 부르게 돼서). 다음 날 아침 점검의 알람 줄에 나옵니다.
- **규정 변경 감시** (`kw-rulewatch`, 월요일 09:00): 학칙·학칙 시행세칙·다전공 내규 2개·조기졸업·장학·수업 운영·교환학생·수강신청·계절수업·전과 규정(11개)은 rule.kw.ac.kr의 최신 `SEQ_HISTORY`로, 학사안내·장학·증명서 페이지 13개(bachelor_info01·03·04·05·07·08·11·12·13, summary, scholarship01·02, certificate01)는 본문 해시로 봅니다. 한 번에 규정은 `RULE_DAILY_CAP`(8)개, www는 그날 남은 몫만 읽어서 가장 오래 안 본 것부터 돌아가며 봅니다(규정은 2주에 한 번 이상). 바뀌면 `📘 학칙이 바뀌었어요 (2026.10.28 → 2026.11.20) · <링크> · 지식베이스 다시 만들기 필요`가 올라옵니다.
  - 처음 본 페이지는 기록만 합니다(kw-public `RULEWATCH#<id>`). 못 읽은 페이지는 그대로 두고 `kw-collector-needs-human`이 울립니다.
  - 수집기와 같은 서버별 게이트, robots 기록, `/kw/collector/enabled` 스위치를 씁니다. www는 그날 목록 수집에 쓰고 남는 몫만 써서, 못 본 페이지는 다음 주에 먼저 봅니다.
- **운영자 명령**: 서버 관리 권한이 있는 사람에게만 보이고, 처리할 때도 권한을 다시 확인합니다. 어느 채널에서나 쓸 수 있고 답은 쓴 사람에게만 보입니다.
  - `/초대회수 member:@멤버`: 그 멤버가 디스코드에서 받은 초대 코드를 모두 회수합니다. 그 코드로 연결한 PC와 커넥터는 1분 안에 끊깁니다. 멤버의 한도(3개)는 쓴 채로 남아 새 코드를 받지 못합니다.
  - `/초대현황`: 오늘·전체 초대 수와 한도(한 사람당 3개, 하루 50개).

### 초대를 DynamoDB 한 곳으로 옮기기

손으로 만든 초대(SSM `/kw/mcp/tokens`)와 디스코드에서 받은 초대(kw-bridge `INVITE#`)를 kw-bridge 하나로 모읍니다.
1. `uv run python scripts/invites_admin.py migrate`로 계정·테이블 ARN과 숫자를 보고 `--apply --expect-account <계정ID>`로 옮깁니다. 목록의 해시마다 `INVITE#<hash>`(issued_to·source `manual`)가 생기고, 그 초대의 PC 수(`devices`)는 그대로입니다. 다시 돌려도 바뀌는 것이 없습니다. 전체 초대 수(`DINVITES#total`)도 이때 맞춥니다. SSM 목록이 비었거나 없으면 아무것도 쓰지 않고 멈춥니다.
2. `cdk deploy -c invitesSsm=0`으로 배포합니다. Bridge·PublicMcp에 `KW_INVITES_SSM=0`이 붙어 SSM 목록을 읽지 않고, `/kw/mcp/tokens` 읽기 권한도 빠집니다. 되돌리려면 플래그 없이 다시 배포합니다. 이 배포 전까지는 옮긴 초대도 SSM 목록에 있어야 살아 있어서, 목록에서 해시를 빼면 예전처럼 회수됩니다.
3. 일주일쯤 문제가 없으면 소유자 확인을 받고 `aws ssm delete-parameter --region ap-northeast-2 --name /kw/mcp/tokens`로 지운 뒤, `infra/cdk.json`의 context에 `"invitesSsm": "0"`을 넣어 둡니다. **목록을 지운 뒤 플래그 없이 배포하면 손으로 만든 초대가 모두 끊깁니다.**

그 뒤 손으로 만든 초대 하나를 회수할 때는 `scripts/invites_admin.py revoke --hash <sha256>`(계획만) → `--apply --expect-account <계정ID>`를 씁니다. 2번 배포 전이라면 SSM 목록에서도 빼야 끊깁니다(명령이 알려 줌).

## 스위치와 비밀값 (SSM, CDK가 만들지 않음)

| 파라미터 | 의미 |
|---|---|
| `/kw/collector/enabled` | `true`일 때만 수집. 없으면 꺼짐 |
| `/kw/collector/notify` | `true`일 때만 Discord 전송. 없으면 꺼짐 |
| `/kw/discord/bot-token` | 봇 토큰 (SecureString). 본인이 직접 넣음 |
| `/kw/discord/channels` | `{"notice": "<채널ID>", "academic": ..., "scholarship": ..., "career": ..., "international": ..., "department": ..., "ops": ...}` (`department`는 선택, `ops`는 `discord_setup.py`가 #운영을 찾아 씀) |
| `/kw/discord/public-key` | Discord 앱의 공개키(Ed25519, 16진수). 버튼 요청 서명 확인용. 본인이 직접 넣음 |
| `/kw/discord/roles` | `scripts/discord_setup.py`가 씀: `{"guild": ..., "roles": {주제: 역할ID}, "menu": {"channel", "message"}}` |
| `/kw/mcp/tokens` | 초대·공개 MCP 토큰의 SHA-256 해시 목록 (JSON 배열). `invitesSsm=0`으로 배포한 뒤로는 읽지 않음(위 '초대를 DynamoDB 한 곳으로 옮기기') |
| `/kw/bridge/jwt-secret` | 액세스 토큰 서명 키 (SecureString) |

bridge 비밀값은 값이 화면에 나오지 않게 한 번만 만듭니다.

```bash
aws ssm put-parameter --name /kw/bridge/jwt-secret --type SecureString --value "$(openssl rand -base64 48)"
```

봇 토큰은 Discord 개발자 포털에서 [Reset Token]을 눌러 복사한 뒤, 아래 명령을 터미널에서 직접 실행해 넣습니다. 토큰이 화면이나 셸 기록에 남지 않습니다.

```bash
aws ssm put-parameter --region ap-northeast-2 --name /kw/discord/bot-token --type SecureString --overwrite --value "$(pbpaste)" && pbcopy < /dev/null
```

## 개발

```bash
uv sync
uv run pytest -q
./scripts/build_lambda.sh          # build/lambda (arm64, Python 3.13). ../kw-mcp/dist/release(서명된 릴리스)가 있어야 함
cd infra && npm install && ./node_modules/.bin/cdk synth
```

## 배포

bridge Lambda에는 kw-mcp의 서명된 릴리스가 그대로 들어갑니다(KLAS 로그인 코드를 PC 에이전트와 같이 씀). 서명은 여기서 하지 않습니다.

1. kw-mcp에서 `scripts/release.sh`를 돌립니다. 작업 트리가 깨끗하고 HEAD에 `v<version>` 태그가 있어야 합니다. 테스트와 설치 확인을 거친 wheel, 의존성 고정 파일, Claude 데스크톱 확장(`kw-campus.mcpb`)을 이 Mac 키체인의 릴리스 키로 서명해 `latest.json`과 함께 `dist/release/`에 둡니다. `--dry-run`은 버리는 키로 서명한 연습본(`dist/release-dry-run/`)이라 배포할 수 없습니다.
2. 여기서 `./scripts/build_lambda.sh`를 돌립니다. `src/kwcampus`, `infra/`, `scripts/run_public_mcp.sh`, `pyproject.toml`, `uv.lock` 중 커밋하지 않은 변경(새 파일 포함)이 있으면 멈춥니다. 번들에는 HEAD 커밋을 `kwcampus/BUILD_SHA`로 넣고, bridge가 인스턴스마다 첫 요청에서 `cold_start` 줄에 남깁니다(CloudWatch Logs Insights: `filter event = "cold_start"`로 지금 도는 버전 확인). `../kw-mcp/dist/release`가 없거나 `kw_mcp.release check`(서명·해시 확인)를 통과하지 못하면 멈춥니다. 통과하면 그 wheel을 Lambda에 깔고, 같은 파일들(확장, wheel, 의존성 고정 파일, `latest.json`)을 `/dist/...`로 내려 주도록 복사합니다. kw-mcp가 다른 곳에 있으면 `KW_MCP_DIR`로 알려 줍니다.
3. 아래처럼 `cdk deploy`로 배포합니다.

PC 에이전트는 `latest.json`을 보고 스스로 업데이트하므로, 에이전트를 바꿨다면 kw-mcp의 version을 꼭 올려 새로 릴리스하세요(같은 버전이면 아무도 받지 않음).

**데이터만 바꿀 때** (학사 안내 지식베이스, 졸업·다전공 규칙): kw-mcp에서 `scripts/release.sh data` → 여기서 `./scripts/build_lambda.sh` → `cdk deploy`. `build_lambda.sh`는 `../kw-mcp/dist/data`가 있으면 `kw_mcp.release check-data`(서명·해시)를 통과해야 번들에 넣고, 없으면 전처럼 빌드합니다. 연결 서버는 `/dist/data/`에서 `data.json`과 거기 적힌 파일만 내려 주고, 자기 `school_guide`·`department_curriculum`도 이 자료를 씁니다(`run.sh`가 `KW_DATA_DIR` 설정).

```bash
cd infra
./node_modules/.bin/cdk bootstrap aws://<계정ID>/ap-northeast-2   # 처음 한 번
./node_modules/.bin/cdk deploy        # 알람 메일은 ~/.config/kw-campus/alarm-email 첫 줄(또는 --context alarmEmail=...)
```

알람 메일을 빼고 배포하면 SNS 메일 구독이 지워집니다(#운영으로 가는 `kw-opsalarm` 구독은 그대로입니다). 처음 구독하면 AWS가 확인 메일을 보내고, 그 링크를 눌러야 알람이 옵니다.

### 1.0.0 배포 순서와 사전 점검

1.0.0을 처음 올릴 때 한 번 합니다. 1.0 에이전트와 확장은 bridge의 `?source` 필터와 `department` 요청을 쓰고, bridge는 kw-mcp 릴리스를 그대로 싣기 때문에 순서가 중요합니다.

사전 점검:
1. **AWS 계정**: root로 배포한다면 root에 MFA가 켜져 있는지 확인합니다(콘솔 오른쪽 위 계정 이름 → 보안 자격 증명). 더 나은 방법은 아래 '배포 권한'의 배포용 역할로 옮기는 것입니다. 계정을 빼앗기면 `/kw/bridge/jwt-secret`으로 친구들의 PC 에이전트를 거쳐 KLAS 데이터를 읽을 수 있습니다.
2. **Lambda 동시 실행 한도**: 예약 동시 실행 합계(`infra/kw_campus_stack.py`의 `BRIDGE_CONCURRENCY` + `BRIDGE_RESULT_CONCURRENCY` + 수집기 1, 지금 20 + 5 + 1 = 26)를 빼고도 계정에 100이 남아야 배포됩니다. 아래 값이 126 이상인지 봅니다. 모자라면 Service Quotas → AWS Lambda → Concurrent executions를 늘려 승인된 뒤 배포합니다.
   ```bash
   aws lambda get-account-settings --region ap-northeast-2 --query AccountLimit.ConcurrentExecutions
   ```
3. **1.0 전에 등록한 PC**: `invite_hash`가 생기기 전에 등록한 기기(운영자 PC 등)는 초대를 회수해도 끊기지 않고, 그 기기의 예전 갱신 토큰(`REFRESH#`)은 `kw-mcp connections`에 보이지 않습니다. 아래 명령으로 찾아 각 PC의 `kw-mcp status`에 나오는 기기 ID와 맞춰 봅니다. 배포가 끝난 뒤 그 PC에 1.0을 설치하고 `kw-mcp unlink` → `kw-mcp link <초대코드>`로 다시 연결합니다(커넥터는 새 연결 코드로 다시 승인). 더 쓰지 않는 PC면 `kw-mcp unlink`만 합니다. unlink하면 서버의 기기 기록이 지워지므로 남은 `REFRESH#` 토큰도 더는 쓰이지 않습니다.
   ```bash
   aws dynamodb scan --region ap-northeast-2 --table-name kw-bridge \
     --filter-expression 'SK = :m AND begins_with(PK, :d) AND attribute_not_exists(invite_hash)' \
     --expression-attribute-values '{":m": {"S": "META"}, ":d": {"S": "DEV#"}}' --projection-expression 'PK, created_at, last_seen'
   ```
4. **릴리스 키 백업**: 서명 키는 이 Mac 키체인(서비스 `kw-campus-release`, 계정 `signing-key`)에만 있습니다. 잃으면 이미 설치된 에이전트에 새 버전을 보낼 수 없습니다(키를 바꾸면 모든 PC에서 다시 설치해야 함). 암호화한 사본을 오프라인 저장소(USB 등)에 둡니다. 키는 화면에 나오지 않고 바로 암호화되며, openssl이 터미널에서 암호를 묻습니다. 그 암호는 키와 따로(비밀번호 관리자 등) 보관합니다.
   ```bash
   security find-generic-password -s kw-campus-release -a signing-key -w \
     | openssl enc -aes-256-cbc -pbkdf2 -iter 600000 -salt -out /Volumes/<USB>/kw-release-key.enc
   # 되살리기 (kw-mcp 폴더에서)
   openssl enc -d -aes-256-cbc -pbkdf2 -iter 600000 -in /Volumes/<USB>/kw-release-key.enc \
     | uv run python -c "import keyring, sys; keyring.set_password('kw-campus-release', 'signing-key', sys.stdin.read().strip())"
   ```

배포 순서:
1. kw-mcp: `pyproject.toml`과 `manifest.json`의 version을 `1.0.0`으로 올리고 `uv lock`을 돌립니다.
2. kw-mcp: 커밋하고 `git tag v1.0.0`.
3. kw-mcp: `scripts/release.sh` (위 1번). `dist/release/`에 서명된 1.0.0이 생깁니다.
4. kw-campus: `uv lock`으로 kw-mcp 1.0.0을 다시 읽고 커밋합니다. 안 하면 `build_lambda.sh`의 `uv export --locked`가 멈춥니다. Lambda는 kw-mcp의 의존성을 이 잠금 파일에서 받으므로 `git diff uv.lock`으로 다른 버전이 바뀌었는지도 봅니다.
5. kw-campus: `./scripts/build_lambda.sh`. 릴리스 버전이 kw-mcp 폴더의 version과 다르거나, wheel의 `kw_mcp/*.py`가 `src/kw_mcp/*.py`와 한 바이트라도 다르면 멈춥니다(테스트는 kw-mcp 폴더의 코드로 돌았으니 Lambda에도 같은 코드가 들어가야 함).
6. `cdk deploy`.
7. 배포가 끝난 뒤에 초대 링크를 보냅니다. 이미 설치된 에이전트는 `latest.json`을 보고 스스로 1.0.0으로 올라갑니다.

### 배포 권한 (root 대신)

지금은 root 로그인으로 배포하고 있습니다. 바꾸는 순서는 이렇습니다(계정 보안 설정이라 직접 합니다).
1. AWS 콘솔 → IAM Identity Center → 사용 설정(서울 리전) → 사용자 하나 만들기.
2. 권한 세트를 만들고 인라인 정책으로 `sts:AssumeRole`을 `arn:aws:iam::<계정ID>:role/cdk-hnb659fds-*`에만 허용, 여기에 `ReadOnlyAccess`를 붙임. CDK는 bootstrap 때 만든 이 역할들로 배포하므로 사용자 자체에는 넓은 권한이 필요 없습니다.
3. SSM 비밀값을 넣을 때만 쓰는 두 번째 권한 세트: `ssm:PutParameter`를 `arn:aws:ssm:ap-northeast-2:<계정ID>:parameter/kw/*`에만 허용.
4. 계정에 할당 → `aws configure sso`로 프로필 등록 → `aws sso login --profile kw` → `AWS_PROFILE=kw ./node_modules/.bin/cdk deploy`.
5. 잘 되면 root 액세스 키가 있으면 지우고, root에는 MFA를 켜 둡니다.

배포만 해서는 아무 일도 일어나지 않습니다. 수집을 켜는 순서는 다음과 같습니다.
1. `/kw/collector/enabled=true`로 켜고, 첫 수집(기준점 저장)이 끝났는지 확인합니다.
2. 집 PC의 kw-notice-mcp launchd 수집기를 끕니다. 두 곳이 같은 서버를 동시에 긁지 않게 하려는 것입니다.
3. Discord 채널 ID와 봇 토큰을 넣은 뒤 `/kw/collector/notify=true`로 알림을 켭니다.

## 알람 몇 가지

대시보드: [kw-campus](https://ap-northeast-2.console.aws.amazon.com/cloudwatch/home?region=ap-northeast-2#dashboards/dashboard/kw-campus). 브리지·수집·Discord 지표와 kw-* 알람 상태를 한 화면에 모았습니다(CDK가 만듦, 지표 50개 미만이라 무료).

- `kw-collector-code-error`: 수집기가 다른 게시판을 계속 돌리려고 삼킨 예외(`main_error`, `<게시판>_error` 로그)가 한 시간에 1번 이상. Lambda Errors에는 안 잡히는 코드 문제입니다. 로그에서 그 줄의 `error`(예외 이름)를 봅니다.
- `kw-collector-heartbeat`: 평일 09~19시(KST)에 학교 홈페이지 공지 목록 요청(`Fetched`, 막힌 요청도 셈)이 두 시간 연속 0번. CloudWatch 알람은 시간대를 정할 수 없어 지표 계산식 `IF(DAY(m) <= 5 AND HOUR(m) <= 9, m, 1)`(UTC 00~09시 = KST 09~18시, 같은 요일)로 그 밖의 시간은 1로 둡니다. 일정이 멈췄거나, 서버가 쉬는 중(`kw-collector-blocked`가 같이 울림)이거나, 수집 스위치를 일부러 껐을 때 울립니다. 껐을 때는 다시 켤 때까지 무시합니다.
- `kw-collector-extract-auth`: 쓸 수 있는 모델 키가 하나도 없어 공지 요약이 멈춤(`ExtractAuthFail`). 메일과 #운영 즉시 알림은 보내지 않고 아침 점검의 알람 줄에만 나옵니다. 공지 수집과 알림은 그대로 돌고, 요약만 키를 바꿀 때까지 기다립니다. 한쪽 키만 실패하면 다른 쪽이 처리하고 `extract_auth_failed` 로그만 남깁니다. 수집기 Lambda는 OpenAI를 먼저, Claude를 예비로 씁니다(`KW_EXTRACT_PROVIDER`).
- 수집기 throttles 알람은 없습니다. 수집기는 일부러 한 번에 하나만 돌고, 겹친 실행은 Lambda가 5분까지 다시 시도합니다. 목록 수집이 정말 멈추면 `kw-collector-heartbeat`가 울립니다.
- `kw-campus-parse-empty`: 학식·학사일정 페이지가 왔는데 하나도 읽지 못함(`no_table`, `no_events`). 페이지 모양이 바뀐 것이라 `campus.parse_cafeteria`·`parse_calendar`를 고칩니다. 식단이 비어 있는 주(`no_meals`, 방학)는 세지 않습니다. 표가 없는 학식 페이지(`no_table`)는 평일에, 페이지에 방학·휴무 같은 말이 없고 다른 주 날짜만 보이지 않을 때만 셉니다(아니면 `closed`). 12월에 읽는 다음 해 학사일정(`calendar_next_year`)은 아직 안 올라온 때가 많아 비어 있어도 세지 않습니다.
- `kw-bridge-agent-breaker`: 응답 없는 PC로 가는 요청을 바로 끊은 횟수(`AgentOutcomeBreaker`)가 15분에 10번 이상. 한두 대가 잠들어 있는 건 정상이고, 많으면 에이전트 배포나 KLAS 쪽 문제를 봅니다(`kw-bridge-agent-timeouts`와 같이 봄).

**복구**: `kw-public`과 `kw-delivery`는 시점 복구(PITR, 35일)가 켜져 있습니다. 되살릴 때는 새 테이블로 복원한 뒤 필요한 행만 옮깁니다(복원은 기존 테이블을 덮지 않음). 제목 속 이름을 지워 달라는 요청을 처리했으면 백업에는 35일 동안 남는다고 답합니다(/privacy에 적음). `kw-bridge`에는 켜지 않습니다(/privacy: 기기·연결 기록 백업 없음).

**알림 재시도**: `kw-remind-tick`(D-day 알림)만 한 번 다시 시도합니다(일정의 재시도 1번, Lambda 비동기 재시도 1번). sender가 단계별 알림과 마감 처리를 `kw-delivery`에 기록하므로 다시 돌아도 두 번 올라가지 않습니다. 나머지 일정은 재시도하지 않습니다.

## 알람 대응: 스트림 DLQ (`kw-stream-dlq`)

dispatcher가 재시도(3번, 배치 나누기)로도 처리하지 못한 kw-public 스트림 배치는 건너뛰고, `kw-stream-dlq`에는 그 배치를 가리키는 메시지만 남습니다(스트림 ARN, 샤드 ID, 시퀀스 번호 범위. 공지 내용은 없음). 레코드 자체는 DynamoDB 스트림에 24시간만 남습니다. 공지는 kw-public에 그대로 있고 알림만 빠진 상태입니다.

1. 원인(`kw-dispatcher` 로그의 오류, SQS 권한 등)을 먼저 고칩니다. `/kw/collector/notify`가 꺼져 있으면 dispatcher는 Discord로 가는 작업을 만들지 않고(전달 기록의 ttl만 옮기는 keep 작업만 보냄) 성공으로 끝나므로, 다시 보내기 전에 켜져 있는지 봅니다.
2. 24시간 안이면 스트림에서 그 범위를 읽어 dispatcher에 다시 넣습니다. dispatcher가 받아 준 메시지만 큐에서 지웁니다(실패하면 그대로 남음). 이미 올라간 공지는 sender의 전달 기록 때문에 다시 올라가지 않습니다. 한 번에 메시지 10개까지 처리하니, 큐가 빌 때까지 되풀이합니다.
   ```bash
   uv run python - <<'EOF'
   import json
   import boto3

   sqs, streams, lam = (boto3.client(s, region_name="ap-northeast-2") for s in ("sqs", "dynamodbstreams", "lambda"))
   url = sqs.get_queue_url(QueueName="kw-stream-dlq")["QueueUrl"]
   for msg in sqs.receive_message(QueueUrl=url, MaxNumberOfMessages=10, VisibilityTimeout=600).get("Messages", []):
       info = json.loads(msg["Body"])["DDBStreamBatchInfo"]
       end = int(info["endSequenceNumber"])
       it = streams.get_shard_iterator(StreamArn=info["streamArn"], ShardId=info["shardId"],
                                       ShardIteratorType="AT_SEQUENCE_NUMBER",
                                       SequenceNumber=info["startSequenceNumber"])["ShardIterator"]
       records = []
       for _ in range(100):
           page = streams.get_records(ShardIterator=it, Limit=100)
           records += [r for r in page["Records"] if int(r["dynamodb"]["SequenceNumber"]) <= end]
           it = page.get("NextShardIterator")
           if not it or any(int(r["dynamodb"]["SequenceNumber"]) >= end for r in page["Records"]):
               break
       out = lam.invoke(FunctionName="kw-dispatcher", Payload=json.dumps({"Records": records}, default=str))
       if "FunctionError" in out:
           print(info["shardId"], "dispatcher failed again; the message stays in the queue")
           continue
       sqs.delete_message(QueueUrl=url, ReceiptHandle=msg["ReceiptHandle"])
       print(info["shardId"], len(records), "records dispatched again")
   EOF
   ```
3. 24시간이 지났으면(`get-shard-iterator`가 `TrimmedDataAccessException`) 스트림 레코드는 없습니다. 알람 시각 즈음 새로 저장된 공지의 글 번호(`kw-public`의 `first_seen`으로 찾음, `collector_admin.py takedown`과 같은 형식)를 골라 새 글로 다시 보냅니다. dispatcher의 규칙(첫 수집분·오래된 고정 글·FAQ는 빼기, 채널 고르기)을 그대로 쓰고, 이미 올라간 공지는 sender가 건너뜁니다. 놓친 수정 알림은 다시 만들 수 없고, 학교가 그 글을 다시 고치면 그때 반영됩니다. 다 보냈으면 `aws sqs purge-queue --region ap-northeast-2 --queue-url <kw-stream-dlq URL>`로 큐를 비웁니다.
   ```bash
   uv run python - <글 번호> <글 번호> ... <<'EOF'
   import json
   import sys

   import boto3
   from boto3.dynamodb.types import TypeSerializer

   sys.path.insert(0, "scripts")
   from collector_admin import notice_key

   table = boto3.resource("dynamodb", region_name="ap-northeast-2").Table("kw-public")
   records = []
   for post_id in sys.argv[1:]:
       item = table.get_item(Key=notice_key(post_id), ConsistentRead=True).get("Item")
       if item and not item.get("removed"):
           image = {k: TypeSerializer().serialize(v) for k, v in item.items()}
           records.append({"eventName": "INSERT", "dynamodb": {"NewImage": image}})
   out = boto3.client("lambda", region_name="ap-northeast-2").invoke(
       FunctionName="kw-dispatcher", Payload=json.dumps({"Records": records}))
   print(len(records), "notices", "failed" if "FunctionError" in out else "dispatched again")
   EOF
   ```
