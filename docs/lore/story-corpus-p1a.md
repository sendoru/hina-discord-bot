# 이슈 #675 P1a · 블루 아카이브 원자료 조사

2026-12-13 KST 기준. 세 후보를 실제로 clone하고, Arisu는 자동화 브랜치 외에 별도 Global·JP 데이터 브랜치를 받아 Python으로 전수 집계했다. 표의 행·파일 수는 각 저장소의 데이터 단위를 따른다. 조사 결과와 스크립트는 프로젝트 바깥에 있다. [이슈 #675](https://github.com/sendoru/hina-discord-bot/issues/675)

## 결론

**기술적으로는 Arisu Global로 한섭 공개분의 상세 텍스트·연출 corpus를 만드는 소규모 PoC가 가능하다.** 《불꽃과 그림자》 38화와 하위 그룹 40개가 모두 연결된다. 《빛으로 나아가는 그녀들의 소야곡》은 이벤트 리플레이 그룹 10개, 기본·수영복·드레스 히나는 인연 스크립트 13개와 모모톡 222행을 확인했다. JP는 동일 그룹·장/화가 확인된 항목의 대체·검증에 쓸 수 있다. 전체 수집·외부 모델 처리·재배포는 권리 범위가 확인될 때까지 보류한다.

**마코토의 탄환 저지는 2장 16화 말미 영상과 17화 도입부를 함께 조사해야 한다.** 16화 하위 그룹에서 실제 재생 명령과 영상·음원 경로가 확인됐다. 17화 데이터에는 이오리의 발포와 일행의 반응이 별도로 남아 있다. 맨손 저지 동작은 복수의 독립 감상 기록에 나오며, 재생 영상의 직접 프레임 확인은 남아 있다. [16화 애니메이션 재생본 후보](https://www.bilibili.tv/en/video/4800637677870080) · [감상 기록 1](https://note.com/mineral_h2o/n/nc4485ed61f60) · [감상 기록 2](https://note.com/lucid_egret5966/n/nf02c5bcd4c3a)

## 후보별 실측

| 확보한 후보 | 구조 및 범위 | 언어 및 손실 | 판단 |
| --- | --- | --- | --- |
| HePudding/ba-storybook | 4/25 HEAD, GitHub 릴리스 목록 비어 있음. 자체 데이터 기준일 4/22. Markdown 2,016개. 메인 310, 이벤트 490, 인연 690, 그룹 53, 미니 5, 프로필 245, 모모톡 223. 에덴조약 3장 1화와 히나 인연 9개, 3개 버전 프로필·모모톡 확인. 게헨나 제2부와 소야곡 이벤트 833의 그룹은 확인되지 않음. | 일본어 본문과 제목·GroupId·인물명. 생성기 `utils/parse_dialogue.py`가 `ScriptKr`에서 화자와 행 유형을 읽고 `TextJp`를 본문으로 삼으며 순수 제어행을 생략한다. 입력 `ba-json`은 checkout에 없음. 메타데이터 집계의 이벤트 492와 실제 MD 490이 다름. | 일본어 읽기 및 인연·모모톡 대조. 장면 연출·최신본 공급에는 손실이 큼. |
| arisu-archive/bluearchive-data | 기본 브랜치는 버전 파일·워크플로·추출 보조 코드. Global 12/8 릴리스/데이터 HEAD, JP 12/9 릴리스/데이터 HEAD. 실제 `ExcelDB`, `Excel`, `Battle`, `Module` 등 확보. 스크립트 Global 410,369행·3,530그룹, JP 429,046행·3,584그룹. | Global의 `script_kr`에 한국어 대사+연출, 별도 JP·EN·TH·TW 필드. JP 브랜치에는 한국어 스크립트와 JP 텍스트. 사람 이름, 효과, 음성 및 미디어 참조 유지. | 주 소스. 원자료 경계와 참조를 그대로 보존하고 한국 서버 공식 공개 목록을 별도로 적용. |
| ba-archive/blue-archive | 7/19 HEAD, GitHub 릴리스 목록 비어 있음. `public/story`에 main JSON 77, favor 480+YAML 122, event 7, other 24, ai 720. 17화 없음. 에덴조약 표본과 히나 인연 13개 있음. event 로컬 7개는 산해경 《오욕내강》이며 인덱스의 14개 중 7개만 실재. 소야곡 로컬 데이터 없음. 모모톡 뷰어 코드와 YAML 확인, 전체 모모톡·프로필·미니·그룹 데이터 범위 미검증. | `content[]`의 `ScriptKr` 및 JP/CN/EN/TH/TW 선택적 번역. 조사한 콘텐츠에서 비어 있지 않은 `TextKr`는 0, 한국어는 `ScriptKr`에 존재. 인연 JP 31,427행, EN 3,667행. 312개 GroupId에 파일이 여러 개 연결돼 경로·출처를 보고 판본을 선택해야 한다. | 오래된 표본 및 연출 파서 참조. viewer `story_id`와 client `GroupId`는 별도 네임스페이스. 예로 파일 `event/10038/1003805.json` 내부 GroupId는 `10038005`다. |
| gacha.gg | 17화 공개 HTML 412,868바이트 확보. 대사 블록·화자 링크·인물 썸네일이 렌더링되고 HTML에 video/audio 태그는 0. 16화와 17화 페이지 표제 대조. | 영어 대사 확인. 17화 첫 부분에서 마코토, 이오리, 치나츠의 발언 순서를 볼 수 있으나 동작과 효과음 행은 빠진다. 사이트는 같은 작품을 Act 2 Vol.2로 분류. | 텍스트와 링크 대조에만 사용. 원문 이용 조건 및 자동 일괄 수집 허용 여부 미확인. |
| ba_storytext | 실제 공개 제2부 인덱스에서 2장 17화 항목 확인. 링크에 물음표가 붙어 있으며 해당 본문 및 사이트 전체 범위 미확보. | 일본어 탐색·장/화 교차 확인. | 보조 인덱스. |

후보와 판본 출처. [Storybook](https://github.com/HePudding/ba-storybook/tree/6c4091603ca76d7d8c3cdb9104933f52cd8cab8e) · [Arisu Global](https://github.com/arisu-archive/bluearchive-data/releases/tag/global-1.96.484093-1811) · [Arisu JP](https://github.com/arisu-archive/bluearchive-data/releases/tag/japan-1.75.479435-r98_rkyy5l219nlfi0nk90qf) · [ba-archive](https://github.com/ba-archive/blue-archive/tree/4ddc9ee241f6028d724346acda190155dc98aaf6) · [gacha.gg 16화](https://www.gacha.gg/blue-archive/story/act-2-volume-2-chapter-2-episode-16) · [gacha.gg 17화](https://www.gacha.gg/blue-archive/story/act-2-volume-2-chapter-2-episode-17) · [ba_storytext 제2부](https://wikiwiki.jp/ba_storytext/メインストーリー/2部)

### Arisu의 나머지 범위와 품질

- 메인 `ScenarioMode`의 `mode_type=1`은 Global·JP 각각 476행. Vol.3 에덴조약과 제2부를 모두 포함한다. 게헨나에서 슬롯의 정확한 이름이 `히나`인 그룹은 14/40개, 제1부 메인 `1/2`에서는 26/540개다. 이 숫자는 슬롯 이름의 하한이며 무대 밖 화자·별칭·언급·영상 등은 별도 판정이 필요하다.
- 그룹/미니 후보 `ScenarioMode` 분류 `2/1` 및 `4/1`의 연결 결과는 Global 65·44개, JP 68·49개다. `ContentsScenario`는 29·33개다. 각 분류의 실제 메뉴명과 모든 혼합 하위 유형을 전수 매핑하지 않았으므로 메뉴별 총 화수로 사용하지 않는다.
- 이벤트 `EventContentScenario` Global 1,024행·62개 이벤트 ID·고유 그룹 참조 1,002개, JP 1,071행·65개 ID·그룹 참조 1,051개. 양쪽 모두 그룹 60 미연결. 원본·복각을 묶는 `original_event_content_id`와 그룹 목록을 함께 보관해야 한다. 소야곡 ID 833의 10개 리플레이 참조는 모두 연결되지만 이벤트 전용 필드·피아노 미니게임·리플레이 밖 분기의 완전성은 미확인. [넥슨 한국 App Store 업데이트 이력](https://apps.apple.com/kr/app/id1571873795) · [넥슨 이벤트 발표](https://www.gamespress.com/ko-KR/BLUE-ARCHIVE-TAKES-CENTER-STAGE-IN-NEW-EVENT-STORY-BASKING-IN-THE-BRIL) · [Schale DB 이벤트 ID 833](https://schaledb.com/event/833/stage/8332306)
- 인연 `AcademyFavorSchedule` Global 1,149행, JP 1,194행. 참조 그룹은 모두 연결. 히나 `10004 / 10022 / 10086`의 그룹 수는 양쪽 모두 `6 / 4 / 3`. `AcademyMessanger`의 히나 메시지 수는 각각 `107 / 89 / 26`. 분기·조건·다음 그룹·이미지 경로가 있으며 Global은 KR/JP/EN/TH/TW, JP는 KR/JP. `LocalizeCharProfile`은 Global 288행, JP 294행이며 세 히나 모두 확인. 별도 SNS 테이블도 존재하고 모모톡 집계와는 독립적이다.
- 메인 Global은 제2부 오디세이아 1장 그룹 `221090`–`221140` 여섯 개의 메타데이터는 있으나 스크립트가 없고 JP에서는 연결된다. 공식 12/8 안내는 **전반** 공개다. 날짜·표시 플래그·양쪽 메타데이터에 있다는 이유로 미공개 후반까지 채택하면 안 된다. [넥슨게임즈 12/8 발표](https://www.srv.natgames.co.kr/media_event/533)
- Global은 스크립트 파일을 4개, JP는 3개로 분할한다. 한 GroupId가 여러 shard에 걸친 사례는 각각 8개·2개다. 행 순서와 `selection_group`을 보존하고 선택 분기·teen 변형·동일 대사의 반복을 본문 문자열만으로 병합하지 않는다. GroupId에 여러 파일이 연결되는 ba-archive도 경로마다 원본·가공판 가능성을 따로 검토한다.

## 대표 장면의 원자료

`ScenarioModeExcel`에서 공식 제2부 Vol.1은 `mode_type=1, sub_type=3, volume_id=2, display_volume_id="1"`이다. 1장 17화, 2장 21화이며 Global은 38개 모드 모두 2026-11-10 11:00의 `scenario_open_date`를 갖는다. 집계는 모드별 front/back 더미가 아닌 0이 아닌 그룹 참조를 사용했고, 40개 모두 양쪽에 존재한다. [넥슨 11/10 공지](https://forum.nexon.com/bluearchive/board_view?board=1076&thread=3566313) · [넥슨게임즈 공개 발표](https://box.natgames.co.kr/media_event_en/554?page=1)

| 한국 서버 에피소드 | 실제 계보 및 관찰 |
| --- | --- |
| 2장 16화 | `mode_id=212160` → front `[212160, 212161, 212162]`에 각각 199/4/4행. 첫 그룹 말미에 이오리와 치나츠가 작전을 이어가고 화면이 검게 바뀐다. 둘째 그룹의 `ScenarioScriptExcel_0.json:data_list[98699]`(Global, 0-based)에 `#videons2;11014`. JP는 인덱스 98700. `VideoExcel.id=11014`의 영상 경로는 `Scenario/Main/212000_MV_Video`, 음원은 `Scenario/Main/212000_MV_Sound`. 셋째 그룹은 다음 화를 예고한다. |
| 2장 17화 | `mode_id=group_id=212170`. Global `data_list[98705..99103]`, JP `[98706..99104]`. 총 399행. 한국어 스크립트·JP 텍스트·공통 연출 필드를 투영한 순차 SHA-256이 두 판본에서 동일하다. JP/EN 등 번역 본문은 각 139행. 효과음 88, 배경 48, 전환 18, 배경 효과 46, BGM 6행. 팝업과 음성 ID 0이 아닌 행은 0개. 시작부 슬롯에 마코토→이오리, 총성과 이오리의 흔들림·발포 효과→낙하 음향과 숨김→치나츠의 반응이 순서대로 남는다. 이 화의 별도 영상 명령은 확인되지 않았다. |

슬롯 헤더에는 위치·인물 라벨·표정 코드가 있고, 슬롯 번호를 대상으로 등장·숨김·이동·흔들림·감정 아이콘이 이어진다. `#na` 등 별도 화자나 내레이션이 있는 명령도 있다. 기본 발화 형식으로 잡은 17화의 화자 중 히나 25회, 이오리 26회, 마코토 13회다. 이 집계는 서술·선생 선택지 및 특수 화자를 포함한 대사 총합과 다르다. `ScenarioCharacterNameExcel`에는 Global 2,767개·JP 2,837개 레코드가 있으며 동일 이름의 다른 Spine/외형 레코드가 공존한다. 슬롯 라벨의 표시 이름과 캐릭터의 영속 ID는 1:1로 가정할 수 없다.

17화 도입부의 배경 ID는 `BG_Black`·`BG_GehennaCentral_Ruin`, 효과는 `BG_BigDust_L`로 조회된다. 에피소드 전체에 정적 CG 경로도 존재한다. 일반적으로 팝업 참조는 Global 3,747행·JP 3,989행, 0이 아닌 배경 참조는 각각 32,742행·34,389행이다. 인물 스프라이트, 표정 코드, 효과음 키, CG·영상 경로까지 인덱싱할 수 있지만 테이블 checkout에는 재생 파일 본체가 없었다. 대기와 화면 암전은 장면 전환 후보이며, 발포·낙하 키는 탄환의 궤적이나 누가 어떻게 막았는지까지 표현하지 않는다.

**복원 판정.** 영상이 재생된 위치는 16화 마지막 하위 그룹으로 원자료에서 확정된다. 영상 내용은 16화로 표기된 공개 재생본 설명과 맨손 저지를 언급한 감상 두 건이 뒷받침한다. 이 조사에서 권한 있는 로컬 영상이나 영상 도구가 받을 수 있는 첨부를 확보하지 못해 프레임·소리와 에셋 자체의 동일성은 검증하지 못했다. corpus에서는 `212160 / 212161 / video:11014`를 검증 대기 근거로 두고 17화 도입부는 후속 장면으로 연결한다. 인물의 영속 능력이나 탄종, 정확한 손동작도 이 근거만으로 일반화할 수 없다.

## 한섭 공개 범위 필터

1. 공식 한섭 공지·앱 업데이트·게임 내 실제 목록으로 공개 장부를 만든다. `region=KR`, KST 공개 시점, 콘텐츠 유형, 공식 부/권/장/화 또는 이벤트/캐릭터 ID, 원문 링크와 해당 범위, 확인자를 기록한다. 날짜만 보이는 공지는 정확한 KST 시각을 추정하지 않는다.
2. Global의 모드 ID와 front/back GroupId를 조인해 후보를 만들고 공식 제목/장/화, 분할 범위에서 사람이 한 번 확인한다. 공개일과 `open/hide`, 실제 그룹 존재는 보조 검증으로 쓴다. 이벤트는 시즌/복각과 리플레이 행을 조인한다. 인연·프로필은 해당 버전의 한섭 출시 및 실제 인연 해금 가능 여부를 확인한다. 미니·그룹의 별도 공개 근거가 없거나 장/화 경계가 모호하면 보류한다.
3. 공식 확인 목록에 있는 정확한 에피소드/그룹만 내보낸다. 시간 누락, 날짜 불일치, 비공개/선행, 제목 충돌, JP 단독 발견 등은 검수 대기열에 남긴다. JP/EN은 이미 확인한 동일 그룹에 한해 언어 출처와 판본을 붙여 사용한다. 예로 게헨나 38화는 포함할 수 있으며 오디세이아 후반 6그룹은 JP에 있어도 포함 근거가 없다.
4. 일관된 근거 키로 `source + branch/build + commit + relative_path + group_id + group ordinal`을 저장한다. 물리 shard/행 위치와 해당 행/그룹 해시도 보존한다. 업데이트 시에는 GroupId·순서·해시를 비교해 재검수할 변경분을 좁히며, 단순 행 번호를 영속 ID로 취급하지 않는다.

## 자료 이용과 자동화의 경계

- Storybook의 LICENSE는 MIT이며 README는 코드와 게임 자료를 구별한다. ba-archive 루트는 AGPL-3.0이고 플레이어 패키지 선언은 GPL-3.0이다. 소스 재사용 시 해당 경로의 적용 범위를 확인해야 한다. Arisu 자동화 README에는 MIT 표기가 있으나 조사 checkout에 독립 LICENSE 파일은 없었다. 어느 코드 라이선스에서도 게임 대사·CG·음향·영상에 대한 별도 권리 허락은 확인되지 않았다.
- [넥슨 게임IP 사용 가이드](https://member.nexon.com/policy/gameipguide.aspx)는 창작성이 추가된 UGC를 다루며, 비영리 앱 제작은 고객센터에 개별 문의하도록 안내한다. [블루 아카이브 한국 운영정책](https://m.nexon.com/terms/634) 및 [Steam EULA](https://store.steampowered.com/eula/3557620_eula_0)는 각각 적용 범위가 있는 별도 문서다. 공개 Git 미러에서 파일을 읽을 수 있다는 사실로 지속 수집, 원본 로컬 보관, 외부 LLM 전송, 파생 결과 공개의 허용 조건을 확정할 수 없다. 이번 조사의 로컬 사본은 임시 위치에 있으며 보고서와 수치는 원문 전문이나 원본 에셋을 포함하지 않는다. 운영 단계에 앞서 실제 사용 형태별 권한을 확인한다. 원자료 공유 허용 범위가 불명확하면 공개 링크·행 위치·짧은 자체 서술을 쓰고, 대량 복제·업로드·재배포는 보류한다.
- Arisu 워크플로는 [assets-dumper](https://github.com/arisu-archive/assets-dumper)와 테이블 변환·분할 도구를 사용한다. 기존 공개 데이터 브랜치로 이번 조사 목적을 충족했다. 클라이언트 접근 제한이나 암호화 우회, 비공개 에셋 / 외부 CDN 재수집은 실행하지 않았다. 영상은 한섭 게임 내 정상 재생 또는 사용 권한이 확인된 원본이 다음 검증 지점이다. JP 위키·gacha.gg의 일괄 취득 권한도 확인되지 않았다.
- 자동화할 수 있는 작업은 테이블 조인, 다국어 보존, 순서·분기 유지, 연출 명령·에셋 참조 색인, 공개 장부 조인, 누락·중복·스냅샷 차이 탐지다. 장면 경계는 휴리스틱이다. 화면 밖 인물, 슬롯 별칭, 선택지의 실제 진행, 시각 사건과 대상, 인과, 기억·인지 범위, 번역 뉘앙스는 표본에서 사람이 확인한다. 전량 비용·검수 시간·처리 실패율은 미측정이다.

## P1b 권장 실험 계획

1. **소스와 표본 고정.** Global 커밋과 한섭 공개 장부를 고정하고 각 장면의 원자료 해시를 보관한다. 게헨나 2장 16화 마지막 영상과 17화 도입부, 소야곡 `10031005`의 짧은 구간, 에덴조약 `33010`, 히나 인연 `1000402`, 히나가 부재하는 게헨나 2장 1화의 사츠키 설명을 사용한다. 영상 프레임 접근이 계속 막히면 해당 항목은 위치만 확보된 상태로 유지한다.
2. **동일 입력으로 A/B/C.** A는 순서 있는 장면과 근거 위치, B는 세부 행동과 일상 소재까지 남긴 장면 요약, C는 사건·관계·소재 구조화. A부터 오프라인 규칙으로 검증하며 B/C는 fixture 또는 적법한 로컬 처리 경로부터 사용한다. 원격·유료 실행은 권한·비용 확인 이후 별도 승인으로 다룬다.
3. **검수 기준.** 각 표본에서 직접 경험·전언·공개 정보·관객 전용·인지 미확인을 구별하고, 생성 항목마다 `group_id`, 순서 범위, 필요 시 미디어 ID·타임코드를 요구한다. 탄환 저지 회귀는 16화 영상 위치 매핑과 저지 사건의 프레임 확인을 분리 채점한다. 영상이 없는 입력에서 해당 동작을 단정하면 근거 오류로 기록한다. 사람 검수 정답으로 사건·세부 보존율, 근거 오류·인지 오류, 스포일러, 행 추적, 검수 분량을 비교하고 입력 크기·소요 시간도 재현 가능하게 측정한다.

## 재현

Python 3.10 이상과 Git이 필요하다. 원자료는 프로젝트 밖에 둔다. 각 clone 뒤 `git rev-parse HEAD`로 다음 커밋을 확인한다. HEAD가 이동했으면 해당 커밋을 직접 fetch하여 detached checkout으로 고정한다. HTML은 작은 선택 표본이며 생략 가능하다. 버전 고정 시 동일 JSON을 비교할 수 있고 HTML은 화면 내용 변경에 따라 해시가 달라질 수 있다.

```bash
base=/tmp/hina-675
git clone --depth 1 https://github.com/HePudding/ba-storybook.git "$base-storybook"
git clone --depth 1 https://github.com/ba-archive/blue-archive.git "$base-archive"
git clone --depth 1 https://github.com/arisu-archive/bluearchive-data.git "$base-arisu"
git clone --depth 1 --branch global https://github.com/arisu-archive/bluearchive-data.git "$base-global"
git clone --depth 1 --branch japan https://github.com/arisu-archive/bluearchive-data.git "$base-japan"

python3 scripts/audit_story_sources.py --storybook "$base-storybook" --archive "$base-archive" \
  --arisu "$base-arisu" --global "$base-global" --japan "$base-japan" > measurements.json
```

| Checkout | Commit |
| --- | --- |
| Storybook | `6c4091603ca76d7d8c3cdb9104933f52cd8cab8e` |
| ba-archive | `4ddc9ee241f6028d724346acda190155dc98aaf6` |
| Arisu 자동화 | `df7d09b8c0de8b769d57ed018bf86b1dfc41b51f` |
| Arisu Global | `351ea8afd717e7eca9a5fe8c772c4c7c100de788` |
| Arisu JP | `5b1f47982498801b9f07368f419e3fc10c217717` |

실측 때는 선택 인수 `--gacha-html /tmp/hina-675-gacha.html`로 17화 공개 HTML도 집계했다. 스크립트는 입력 파일을 읽고 집계, 식별자, 선택한 연출 메타데이터를 stdout에 출력한다.

검증은 Python 구문 컴파일, 동일 입력 재실행과 바이트 단위 결과 비교, 표본 단언으로 수행했다. 38화와 하위 그룹 40개 연결, GroupId 212161의 영상 ID, 17화 399행 및 판본 간 투영 해시 일치, 소야곡 10개 그룹, 히나 인연·모모톡 수와 누락 표본 단언이 모두 통과했다.

후속 작업은 [P1b-1 오프라인 장면 변환](story-corpus-p1b-1.md)에 기록했다.
