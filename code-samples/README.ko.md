# 코드 샘플

> 🇬🇧 English: [README.md](./README.md)

> 서비스 코드는 비공개지만, 운영 코드에서 로직을 그대로 떼어 온 발췌본 몇 개를 이 폴더에 둡니다.

이 저장소의 다른 문서가 시스템을 글로 설명한다면, 이 폴더는 **그 판단이 코드에서 어떤 모양인지** 보여 줍니다.

1. [비밀글 권한](#비밀글-권한)
2. [반응과 읽음](#반응과-읽음)
3. [감사 로그](#감사-로그)
4. [가입 사진 방어](#가입-사진-방어)
5. [갤러리 변경 동기화](#갤러리-변경-동기화)
6. [updated_at 트리거](#updated_at-트리거)
7. [본문 검사기](#본문-검사기)

## 왜 이 파일들인가

그림숲은 미술학원 한 곳의 학부모, 학생, 선생님이 쓰는 작은 서비스입니다. 작아도 쓰는 사람은 진짜라서, 어려웠던 곳은 규모가 아니라 **당연해 보이는 코드가 조용히 틀리는 자리**였습니다. 테스트는 전부 통과하는데 엉뚱한 사람이 들어오거나, 남아야 할 기록이 빠지거나, 학부모가 가입 화면에서 튕겨 나가는 식이었습니다.

여기 있는 파일은 하나하나가 그런 자리에서 나왔습니다. 두 가지 기준으로 골랐습니다.

- 공개해도 운영과 보안에 영향이 없습니다.
- 설계 판단이 코드에 드러나고, 옆 주석이 **왜 그렇게 했는지**를 말해 줍니다.

## 무엇이 있나

### 비밀글 권한

- **문제:** 비밀글은 쓴 사람과 선생님만 봐야 하고, 쓴 아이의 부모에게도 보이면 안 됩니다. 그런데 글 하나에 닿는 통로가 여럿이라 하나만 막으면 다른 문으로 들어옵니다.
- **코드가 하는 일:** 탭별 역할 화이트리스트를 두고 **모든** 통로가 `can_view_post` 하나를 부르게 했습니다. 규칙이 한 곳에만 있습니다.
- **테스트:** 화면에서 가리는 것만으로는 방어가 되지 않으므로, 문을 전부 두드려 404 가 나오는지 확인합니다. 목록 응답에 빈 껍데기만 가는지와 사진 주소가 발급되지 않는지까지 봅니다.
- **원본:** `community/service.py` 의 권한 판정 블록. `tests/test_community.py` 의 비밀글 테스트와 거기 필요한 헬퍼.
- **파일:** `community_permissions.py` [en](./en/community_permissions.py) · [ko](./ko/community_permissions.py) · `test_private_posts.py` [en](./en/test_private_posts.py) · [ko](./ko/test_private_posts.py)

### 반응과 읽음

- **문제:** 빠르게 두 번 누르면 요청끼리 경쟁해서 두 번째가 500 이 됩니다. 푸시는 처음 반응할 때 한 번만 가야 합니다. 세 표를 한 번에 JOIN 해서 세면 줄이 곱해져 숫자가 틀립니다.
- **코드가 하는 일:** `ON CONFLICT DO NOTHING … RETURNING` 으로 판정을 DB 에 맡깁니다. 반응을 떼도 줄은 남긴 채 이모지만 비웁니다. 숫자는 표마다 쿼리 한 번씩으로 셉니다.
- **테스트:** 달기 · 바꾸기 · 떼기가 맞게 동작하는지 확인합니다. 푸시가 처음 한 번만 가는지, 지운 댓글과 뗀 반응이 숫자에서 빠지는지도 봅니다.
- **원본:** `community/service.py` 의 읽음 · 숫자 집계 · 반응. `tests/test_community.py` 의 반응 · 목록 숫자 테스트와 거기 필요한 헬퍼.
- **파일:** `community_reactions.py` [en](./en/community_reactions.py) · [ko](./ko/community_reactions.py) · `test_community_reactions.py` [en](./en/test_community_reactions.py) · [ko](./ko/test_community_reactions.py)

### 감사 로그

- **문제:** 개발자는 DB 를 소유하고 있어서 학부모와 선생님의 대화를 전부 볼 수 있습니다. 이를 막을 방법이 없습니다.
- **코드가 하는 일:** 막는 대신 **보면 흔적이 남게** 했습니다. 표에는 추가만 할 수 있고, 기록에 실패하면 요청도 함께 실패합니다.
- **테스트:** 비공개 저장소에 있으며 여기에는 옮기지 않았습니다.
- **원본:** `models/audit_log.py`(모델)와 `gallery/service.py`(`record_room_open`).
- **파일:** `audit_log.py` [en](./en/audit_log.py) · [ko](./ko/audit_log.py)

### 가입 사진 방어

- **문제:** [인시던트 #1](../docs/incidents.md): 공개 첫날, 프로필 사진 주소가 컬럼보다 길어서 학부모 한 분이 가입하지 못했습니다.
- **코드가 하는 일:** 장식에 불과한 필드가 가입을 막지 못하도록 방어를 두 겹으로 두었습니다. 컬럼을 넓혔고, 그래도 너무 길면 사진만 버리고 계정은 만듭니다.
- **테스트:** 가짜 구글이 늘 짧은 주소만 돌려줘서 테스트가 통과하고 있었습니다. 회귀 테스트는 실제로 터진 길이인 1,132자를 그대로 넣어 봅니다.
- **원본:** `auth/service.py` 의 `MAX_PICTURE_LEN` 과 `_safe_picture`. `tests/test_user_create.py` 의 회귀 테스트와 거기 필요한 가짜 구글 클라이언트.
- **파일:** `signup_picture_guard.py` [en](./en/signup_picture_guard.py) · [ko](./ko/signup_picture_guard.py) · `test_signup_picture_guard.py` [en](./en/test_signup_picture_guard.py) · [ko](./ko/test_signup_picture_guard.py)

### 갤러리 변경 동기화

- **문제:** 갤러리는 3초마다 폴링합니다. 보낸 시각 기준 커서는 새 메시지만 잡아서 삭제와 리액션이 영영 전달되지 않습니다. 또 시각 커서는 폴링 시점에 트랜잭션이 아직 안 끝난 행을 에러 없이 놓칩니다.
- **코드가 하는 일:** `updated_at` 기준의 두 번째 통로를 두고, 지워진 행도 tombstone 으로 실어 보냅니다. 커서는 항상 DB 가 발급하며 조회할 때마다 커서에서 5초를 되감습니다. 빈 폴링은 열 번에 한 번만 로그로 남깁니다. 그림은 [갤러리 문서](../docs/features/gallery.md)에 있습니다.
- **테스트:** 커서 발급과 왕복, offset 없는 시각의 400, 남의 방의 404 를 확인합니다. tombstone 에 다른 정보가 실리지 않는지와 리액션이 보는 사람 기준으로 오는지도 봅니다.
- **원본:** `gallery/service.py` 의 `get_changes` · `SAFE_MARGIN` · 빈 폴링 샘플링 상수. `tests/test_gallery.py` 의 `/changes` 테스트 중 리액션 전파까지와 거기 필요한 헬퍼.
- **파일:** `gallery_changes.py` [en](./en/gallery_changes.py) · [ko](./ko/gallery_changes.py) · `test_gallery_changes.py` [en](./en/test_gallery_changes.py) · [ko](./ko/test_gallery_changes.py)

### updated_at 트리거

- **문제:** `updated_at` 은 ORM 을 거치지 않는 UPDATE 에서도 움직여야 합니다. 안 움직이면 변경이 전파되지 않는데 에러도 나지 않습니다.
- **코드가 하는 일:** 컬럼, 백필, 인덱스, 트리거 순서로 만듭니다. 단계마다 왜 필요한지를 적었습니다.
- **테스트:** 앱 경로가 깨지지 않았는지 지키는 회귀 테스트입니다. 이 테스트가 증명하지 못하는 것을 독스트링에 적어 두었습니다.
- **원본:** `messages.updated_at` 을 추가한 Alembic 마이그레이션 전체. `tests/test_gallery.py` 의 테스트 하나와 거기 필요한 헬퍼.
- **파일:** `updated_at_trigger_migration.py` [en](./en/updated_at_trigger_migration.py) · [ko](./ko/updated_at_trigger_migration.py) · `test_updated_at_trigger.py` [en](./en/test_updated_at_trigger.py) · [ko](./ko/test_updated_at_trigger.py)

### 본문 검사기

- **문제:** 글 본문은 에디터가 만든 JSON 입니다. 화면이 그리지 않는 것을 서버가 받으면 글은 있는데 보이지 않습니다. 깊게 중첩된 본문은 500 으로 끝날 수 있습니다.
- **코드가 하는 일:** 깊이 우선 순회 한 번으로 검사하며 허용 목록을 화면 렌더러와 맞췄습니다. 깊이와 노드 수는 내려가기 전에 확인합니다.
- **테스트:** 전용 테스트는 아직 없습니다.
- **원본:** `community/schemas.py` 의 본문 검사기.
- **파일:** `post_body_validator.py` [en](./en/post_body_validator.py) · [ko](./ko/post_body_validator.py)

## 읽는 법

- **발췌본이라** 이 폴더에 없는 모듈을 import 하고 있어서 단독으로 실행되지 않습니다.
- 로직은 운영 코드와 같고 두 폴더의 코드 줄도 서로 같으며, `en/` 은 주석을 영어로 번역한 버전이고 `ko/` 는 원문 한국어 주석에서 내부 참조, 날짜·결정자 표시, 안 고친 문제 메모를 지운 버전입니다.
- 원본에 없는데 새로 넣은 줄은 생략한 곳의 `… (중략)` 표시와, 원본 두 개를 한 파일에 담은 `audit_log.py` 의 파일 머리줄뿐입니다.
- 오류 문구나 테스트 데이터처럼 코드 안에 있는 한국어 문자열은 코드의 일부라서 두 폴더가 같습니다.
