# Blender MCP architecture and implicit contracts

이 문서는 코드와 테스트에 흩어져 있던 암묵지를 한곳에 모은다. 동작을 바꾸기 전에 해당 절과 연결된 테스트를 먼저 읽는다.

## 1. 프로세스와 스레드

- `blender-mcp.exe`는 stdio JSON-RPC 서버다. 메인 스레드는 stdin을 읽어 제어 응답(`initialize`, `tools/list`, `ping`)을 직접 쓰고, `tools/call`은 요청 id를 `RequestTracker`에 등록한 뒤 단일 워커 스레드로 보낸다.
- stdout은 `Arc<Mutex<BufWriter<Stdout>>>` 하나로만 쓴다. 자식 프로세스나 라이브러리가 stdout에 출력하면 프로토콜이 깨진다.
- Blender 브리지는 별도 TCP 서버다. `127.0.0.1`에만 바인딩하고 `instance.json`의 256-bit 토큰을 `hmac.compare_digest`로 검증한다. 첫 줄은 4KB/2초 제한의 `hello`, 이후 줄은 16MB 제한이다.
- Blender의 `bpy`는 메인 스레드에서만 만진다. TCP 연결 스레드는 작업을 큐에 넣고, 메인 스레드의 `pump()`가 이를 꺼내 실행한다.
  - headless: `while not stop: pump(50ms); wait_for_work(50ms)` — `threading.Event` 기반 이벤트 구동 대기. 유휴 시 CPU를 거의 쓰지 않고, 큐 적재·취소·정지 요청이 오면 즉시 깨어난다. 잡이 활성 상태이거나 대기 중인 작업이 있으면 대기 없이 즉시 반환해 잡 틱과 요청 처리를 지연 없이 진행한다. clear 전후 재확인으로 enqueue와 clear 사이의 wakeup 유실을 막는다.
  - GUI: `bpy.app.timers`의 `_gui_timer_tick`이 `pump(25ms)` 후 5ms 뒤 재예약.
  - 동기 MCP 호출의 왕복 지연은 이제 sleep 간격이 아니라 TCP 왕복과 이벤트 wake 지연이 지배한다.

## 2. 요청 검증과 브리지 전달

- Rust `schemas::validate_tool_call`이 모든 정적 검증을 TCP 전에 수행한다: 경로 allow-list(`BLENDER_MCP_ROOTS`), 확장자, 범위, enum, flat schema, 정수 절단 방지.
- Python 브리지는 같은 규칙을 경계에서 다시 검증한다. Rust를 우회한 직접 TCP 호출도 안전해야 하기 때문이다.
- `render_capture` 전달 직전 Rust가 `params["_mcp_request_id"]`를 요청 id 문자열로 덮어쓴다. 클라이언트가 보낸 값은 신뢰하지 않는다.
- `blender_session`은 Rust가 로컬에서 처리하거나 세션 관리자를 통해 브리지에 전달한다. 나머지 도구는 `bridge_command`로 매핑된다.

## 3. 취소 소유권 (K5)

- 대기 중인 요청 취소는 큐 안에서만 처리한다. 요청은 실행되지 않고 `Tool call cancelled before execution` 오류로 응답하며 브리지에 아무것도 보내지 않는다.
- 실행 중인 요청 취소는 표시만 남긴다. 요청이 끝난 뒤 `finish(id, result)`가 `result.job_id`와 `status == "running"`을 보고 `FinishAction::CancelJob`을 반환하면, 워커가 **응답을 쓴 뒤** `owner_request_id`와 `job_id`를 포함한 sideband `job_cancel`을 보낸다.
- 응답이 끝난 뒤 도착한 취소와 모르는 요청의 취소는 무시한다. 이미 생성된 잡은 `render_capture {mode:"job_cancel", job_id}`로만 멈춘다.
- `RequestTracker`의 네 집합은 모든 요청이 skip 또는 finish되면 비어야 한다. 상태 전이의 전수 검사는 `tests/cancel_ownership_model.rs`에 있다.
- 서버 종료 시에는 `SessionManager::cleanup_on_exit()`만 호출한다. 이 프로세스가 띄운 headless Blender만 정리하고, 재사용하거나 GUI로 띄운 브리지는 다음 MCP 세션을 위해 남긴다. 명시적 `blender_session {action:"shutdown"}`은 기존처럼 브리지를 정지한다.

## 4. 세션과 GUI 애드온

- 호스트 정책은 `src/platform.rs`와 `python/bridge/platform_compat.py`에 모여 있다. 실행 파일 탐색, 인스턴스 경로, 애드온 경로, 루트 구분자, Blender 설정 디렉터리 차단, 시스템 폰트 경로가 두 파일에서 1:1로 맞춰진다.
- `instance.json`은 플랫폼별 경로에 원자적으로 기록된다. Windows는 `%LOCALAPPDATA%\rust-blender-mcp\instance.json`, macOS는 `~/Library/Caches/rust-blender-mcp/instance.json`, Linux는 `$XDG_STATE_HOME` 다음 `~/.local/state` 다음 `$XDG_RUNTIME_DIR` 다음 임시 디렉터리를 쓴다. `BLENDER_MCP_INSTANCE_FILE`이 이 경로를 덮어쓴다. MCP 서버는 먼저 기존 인스턴스를 재사용하고, 없을 때만 `BLENDER_AUTO_LAUNCH` 모드에 따라 Blender를 띄운다.
- `BLENDER_MCP_ROOTS`는 Windows에서 `;`로만 나눈다. macOS와 Linux는 `:`와 `;`를 모두 구분자로 받고 `:`로 합친다. Linux에서는 허용 루트 접두 비교를 대소문자 구분으로 하고, 확장자·제한 디렉터리·보호 파일명 검사는 대소문자를 구분하지 않는다.
- headless 시작 대기 시간은 `BLENDER_STARTUP_TIMEOUT_MS`(기본 45000ms, 5000..=300000ms로 클램프)로 조정한다. 자식 Blender가 조기 종료하면 대기 시간과 무관하게 즉시 실패한다.
- GUI 애드온은 `View3D > Sidebar > MCP Bridge` 패널에서 브리지를 시작/정지한다. 패널의 토큰은 앞 10자만 표시한다.
- `scene_manage new_scene`은 `read_homefile(use_empty=..., load_ui=False, use_factory_startup=True)`를 사용한다. `read_factory_settings`를 쓰면 GUI에서 애드온이 비활성화되어 브리지가 죽는다.
- 애드온 설치(`blender_session install_addon`)는 `scripts/addons/blender_mcp_bridge/__init__.py`와 내부 `bridge/*.py` 단일 패키지로 복사한다. 기본 루트는 Windows `%APPDATA%\Blender Foundation\Blender`, macOS `~/Library/Application Support/Blender`, Linux `${XDG_CONFIG_HOME:-~/.config}/blender`다. `BLENDER_USER_SCRIPTS`가 설정되면 `<BLENDER_USER_SCRIPTS>/addons/blender_mcp_bridge/__init__.py`를 쓴다. 활성화는 Blender 사용자 설정에 남는다.
- `scene_manage open_file`은 기본적으로 `use_scripts=False`로 파일을 연다. 스크립트 자동 실행을 켜지 않는다.

## 5. 잡 생명주기

- `start_test_job`은 씬 상태 스냅샷을 찍고 `job_<ms>_<counter>` 형식의 프로세스 내 고유 id를 만든다. `owner_request_id`는 잡을 만든 MCP 요청 id다.
- `pump()`는 매 주기마다 활성 잡을 한 틱 진행한다. `cancel_requested`가 서 있으면 다음 틱 전에 `_finalize_job(job, "cancelled", ...)`로 끝낸다.
- `_finalize_job`은 모든 종료 경로(완료, 실패, 취소, force release, shutdown)의 단일 출구다. `finalized` 플래그로 스냅샷 복원을 정확히 한 번 수행하고, 복원 예외는 `_last_finished_job["restore_error"]`에 기록만 하고 삼킨다.
- `job_status`는 활성 잡이 없으면 마지막 완료 잡을 돌려준다. 완료된 OpenPose 프레임 래스터화는 `PostProcessState.rasterized_jobs`로 잡당 한 번만 수행한다.
- Python `job_cancel`은 전달된 `owner_request_id`와 `job_id` 각각이 활성 잡과 일치할 때만 취소한다. 하나라도 다르면 취소하지 않고 `cancelled:false`와 이유(`not_owner`/`job_id_mismatch`)를 반환하며, 둘 다 생략한 레거시 사용자 호출은 활성 잡을 취소한다. `_mcp_request_id`는 잡 생성 시에만 소유자 기록에 쓰고 `job_cancel`에서는 읽지 않는다.

## 6. VSE 렌더 게시 트랜잭션

- `_vse_commit_render_outputs`는 이전의 도구 소유 출력(`frames/frame_*.png`, `audio_mix.wav`, `vse_edit.mp4`)을 백업 디렉터리로 옮긴 뒤 `os.replace`로 새 파일을 게시한다. 실패하면 새 파일을 제거하고 이전 파일을 복원한다.
- 예약된 출력 경로가 파일이 아니면(디렉터리 등) 변경 전에 `CONFLICT`로 거부한다. `output_dir`이 파일이어도 `CONFLICT`다.
- 실패 상세는 `stage="commit"`, `failed_stage`, `outputs_written`, `outputs_from_this_call`, `previous_outputs_preserved`, `previous_outputs`, `leftover_outputs`, `note`를 포함한다. 정리 실패로 새 출력이 남으면 `leftover_outputs`에 이름을 적고 `outputs_written`/`outputs_from_this_call`을 true로 보고한다. 거짓으로 "아무것도 남지 않았다"고 하지 않는다.
- `_vse_previous_outputs`는 실제 파일만 센다.
- `_KeyInsertLog.rollback()`은 `originals`에 저장한 최초 트랜잭션 이전 키 상태를 다시 적용한다. 같은 호출에서 생성된 키는 원본이 없으므로 삭제된 상태로 남는다.
- 레거시(메타데이터 없는) 페이드는 `trim`이 span을 바꾸기 전에 `_vse_promote_legacy_fade`로 관리 메타데이터로 승격한다. 그래야 `timeline_start` 이동과 함께 키가 따라간다.
- VSE는 `setup`이 `_vse_edit_scene`으로 표시한 씬만 수정한다. `allow_foreign_scene`은 명시적 탈출구다.
- VSE `render`의 기본 `encoder`는 `auto`다. macOS는 `h264_videotoolbox`, `libx264` 순서로, Windows는 `h264_nvenc`, `h264_amf`, `h264_qsv`, `libx264` 순서로, Linux는 `h264_nvenc`, `h264_vaapi`, `h264_qsv`, `libx264` 순서로 후보를 시험한다. 각 후보는 ffmpeg `-encoders` 확인과 1프레임 preflight 인코딩을 통과해야 선택된다. 명시적 encoder는 다른 encoder로 대체하지 않으며 사용할 수 없거나 preflight가 실패하면 `UNSUPPORTED`를 반환한다. 렌더 결과는 실제 `encoder`와 `hardware_accelerated`를 보고한다.
- VSE 자막 폰트 토큰은 `default`, `sans`, `serif`, `mono`, `noto`, `apple_gothic`, `malgun`, `malgunbd`, `gulim`, `batang`, `dotum`이다. Windows의 `default`와 `malgun`은 `C:\Windows\Fonts\malgun.ttf`를 먼저 찾는다. macOS는 `AppleSDGothicNeo.ttc`, `AppleGothic.ttf`, `Helvetica.ttc`, `SFNS.ttf`를 시험한다. Linux는 `/usr/share/fonts`와 `/usr/local/share/fonts` 아래의 Noto CJK, Nanum, DejaVu, Liberation 경로를 시험한 뒤 `fc-match`를 사용한다. `default`나 생략된 폰트에 시스템 폰트가 없으면 Blender 내장 폰트를 쓴다.
- Cycles 렌더의 GPU backend는 macOS에서 `METAL`, Windows와 Linux에서 `OPTIX`, `CUDA`, `HIP`, `ONEAPI` 순서로 시험한다. GPU 장치가 없으면 CPU로 폴백하고 경고를 남긴다.

## 7. 재질과 텍스처

- `material_crud`의 이미지 텍스처는 기본 UV를 사용한다. 긴 큐브처럼 UV가 0..1로 늘어나는 물체는 `uv_scale: [u, v]`로 Mapping 노드를 넣어 타일링한다.
- UV가 없거나 퇴화하면 `projection: "BOX"`와 Bump/NormalMap 폴백을 사용한다.
- `material_crud create`가 중간에 실패하면 생성한 재질을 제거하고 예외를 다시 던진다. `update`는 노드 트리를 지우기 전에 `uv_scale`, `sheen`, `sheen_roughness`, `bump_strength`, `bump_distance`를 검증한다.
- `sheen`/`sheen_roughness`는 Principled BSDF의 Sheen Weight/Roughness에 매핑한다. `bump_texture`는 이미지 Color를 Bump Height에 연결하고 `bump_strength`/`bump_distance`를 적용한다. `normal_texture`와 함께 주면 normal map이 마지막에 연결되어 우선한다.
- 재질 파라미터는 `mcp_params_json`에 저장되어 `update`가 병합한다.
- `scene_manage update_settings`의 월드 모드는 `world_hdri_path` > `world_sky` > `world_color`/`world_strength` 우선순위다. `world_sky`는 Sky Texture(`SINGLE_SCATTERING`/`MULTIPLE_SCATTERING`/`PREETHAM`/`HOSEK_WILKIE`)를 Background에 연결하고 `sun_elevation_deg`/`sun_rotation_deg`를 라디안으로 변환한다. `view_transform`/`look`/`exposure`는 실패 시 이전 색 관리 값으로 복원한다.
- `object_create GRID`의 `subdivisions: [x, y]`는 Blender `x_subdivisions`/`y_subdivisions`에 그대로 매핑된다. 정점 수는 `(x+1)*(y+1)`이고 UV 레이어가 있다.
- `camera_timeline set_keyframe`의 `value` 대입은 대괄호 경로를 지원한다(`modifiers["Wind"].time_offset`). 마지막 점 바깥의 부모 경로를 `path_resolve`로 얻은 뒤 leaf 속성을 설정한다.

## 8. 기하·카메라 암묵지

- 부모가 있는 객체의 월드 이동·조준은 `matrix_world` 직접 대입 대신 `_translate_world`/`_set_world_location`/`_local_rotation_for_world_basis`를 쓴다. 부모의 비균일 배율·전단 때문에 로컬 축 변환이 필요하다.
- `frame_shot`의 거리 계산은 카메라 뷰 기저의 실제 `rel.z` 범위를 쓴다. 직교 가정으로 계산하면 전단 부모에서 대상이 화면 밖으로 나간다.
- 카메라 내부 파라미터는 `cam.calc_matrix_camera(depsgraph, ...)`에서 뽑고, 유효 해상도는 Blender처럼 `(res * pct) // 100` 버림이다.
- 쿼터니언 키 부호 정렬은 `co.y`뿐 아니라 양쪽 Bezier 핸들 y도 반전하고 곡선을 `update()`한다.
- `parent_type='BONE'` 부착은 월드 행렬을 저장·복원해 tail 기준 순간이동을 막는다.
- `.blend` 열기/저장/에셋 경로는 `BLENDER_MCP_ROOTS` 안이어야 하며 `.blend` 확장자와 `use_scripts=False` 규칙을 지킨다.

## 8.5 브리지 모듈 구조

- `python/blender_mcp_bridge.py`는 애드온 메타데이터·GUI 패널·`register`/`unregister`·CLI만 두고, 나머지 공개 심볼은 `python/bridge/` 모듈에서 재수출한다.
- `bridge/platform_compat.py`는 OS별 실행 파일, 인스턴스 경로, 애드온 경로, 루트 구분자, Blender 설정 디렉터리 차단, Cycles backend, VSE 폰트와 encoder 순서를 제공한다. `bpy`에 의존하지 않으므로 검증 스크립트에서도 import한다.
- `bridge/transport.py`가 TCP 서버, hello 인증, 요청 pump, 잡 수명주기와 dispatch를 담당한다. Windows 부모 감시는 `kernel32` `OpenProcess`/`WaitForSingleObject`를 쓰고, macOS와 Linux는 초기 `os.getppid()`와 `os.kill(pid, 0)`으로 부모 종료를 판별한다.
- `bridge/common.py`는 회전·변환·검증·키프레임 로그·`SceneStateSnapshot` 같은 공용 헬퍼를, `bridge/scene.py`·`objects.py`·`materials.py`·`rig.py`·`camera.py`·`render.py`·`vse.py`는 도구별 핸들러를 담당한다.
- 모듈 간 의존은 `platform_compat`/`common`/`security` → 도구 모듈 → `transport` → 애드온 진입점 방향으로 유지한다. `render`는 `rig`와 `camera`의 헬퍼를 import할 수 있지만 역방향은 금지한다.

## 9. 테스트와 검증

- Rust 통합 테스트는 `tests/common`의 제한 시간 수신, 자식 가드, 임시 폴더 가드를 쓴다. 테스트가 만든 자식만 종료한다.
- `tests/integration_cancel_mock.rs`는 mock TCP 브리지로 취소 소유권을 결정적으로 검증한다.
- `tests/integration_audit_e2e.rs`의 C03 테스트는 첫 브리지 호출로 headless Blender를 띄워 요청을 in-flight로 붙잡고 취소한다. 고정 sleep으로 짧은 요청 창을 노리지 않는다.
- `tests/cancel_ownership_model.rs`는 실제 `RequestTracker`의 모든 인터리빙을 전수 검사한다.
- Python 스위트는 `python/tests/run_all.py --jobs 4`로 병렬 실행할 수 있다. 각 스위트는 자기 임시 폴더와 인스턴스 파일을 쓰고, 실패 시 종료 코드가 0이 아니게 나온다.
- `python/tests/test_cross_platform_compat.py`는 Windows, macOS, Linux 정책을 호스트와 무관하게 단위 테스트한다. Rust 쪽 정책은 `src/platform.rs`의 단위 테스트와 `tests/formal_sandbox_and_png_bounds.rs`가 검증한다.
- pstack verify 스킬(`.pi/skills/verify`)은 공개 MCP stdio로 headless Blender를 구동해 기능별 시나리오 증거를 남긴다. GUI 패널 검증은 `features/gui-addon.md` 절차를 따른다.

## 10. 성능 특성과 한계

- MCP 왕복 지연은 주로 TCP 왕복과 Python 이벤트 wake 지연이다. headless 모드는 `wait_for_work(50ms)`가 유휴 시 블록하고 요청이 들어오면 즉시 깨어나므로 1ms sleep 바닥이 사라졌고, 유휴 CPU 사용도 거의 0에 가깝다. GUI timer는 여전히 5ms 간격이다.
- `render_capture sequence`는 `pump()`당 한 프레임을 진행한다. 실제 EEVEE 프레임 렌더 비용이 지배적이므로 pump 주기를 더 줄여도 렌더 속도는 렌더러 비용에 수렴한다.
- Blender EEVEE 첫 프레임은 셰이더 컴파일로 느리다. 작은 검증 렌더는 samples 1~2, 작은 해상도를 쓴다.
- 테스트 시간은 17개 Blender 프로세스 시작 비용과 렌더 테스트가 지배한다. 병렬 실행은 로컬 CPU/GPU 자원을 더 쓰는 대신 전체 시간을 줄인다.
- 알려진 한계: GUI 애드온 패널 자동 검증은 Windows WinRT OCR과 Orca computer-use가 필요하다. macOS와 Linux 정책은 단위 테스트와 교차 컴파일로 검증했고, 실제 Blender 실행 검증은 Windows 11과 Blender 5.2 LTS에서 수행했다. VSE `auto` 인코딩은 플랫폼 하드웨어 encoder를 시험한 뒤 `libx264`로 폴백한다.
