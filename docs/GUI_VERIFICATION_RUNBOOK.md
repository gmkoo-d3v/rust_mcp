# GUI 애드온 검증 런북

대상: Blender GUI의 `View3D > Sidebar > MCP Bridge` 패널. 헤드리스 실행에는 영향이 없다.

## 자동 확인

```powershell
python scripts/verify_gui_addon.py
python scripts/verify_gui_addon.py --headless-smoke
```

- 소스 검사: 패널 카테고리, 10자 마스킹 토큰(`inst.token[:10]`), start/stop 오퍼레이터, `new_scene`의 `read_homefile(load_ui=False, use_factory_startup=True)` 사용 여부.
- `--headless-smoke`: 임시 appdata에 애드온을 복사하고 Blender 백그라운드에서 `register()`, 패널 `draw()`의 Running/Stopped 라벨과 토큰 마스킹, start/stop 오퍼레이터 id를 확인한 뒤 `unregister()` 한다.

## 설치

실제 GUI Blender에서 확인할 때만 사용자 appdata에 설치한다.

```powershell
python scripts/verify_gui_addon.py --install
```

또는 MCP에서 `blender_session { "action": "install_addon" }`을 호출한다. 설치 경로는 플랫폼별 Blender 사용자 scripts 디렉터리 아래 `addons/blender_mcp_bridge/__init__.py`와 내부 `bridge/*.py` 단일 패키지다. Windows는 `%APPDATA%\Blender Foundation\Blender\5.2\scripts`, macOS는 `~/Library/Application Support/Blender/5.2/scripts`, Linux는 `${XDG_CONFIG_HOME:-~/.config}/blender/5.2/scripts`를 쓴다. `BLENDER_USER_SCRIPTS`가 설정되면 그 아래 `addons/blender_mcp_bridge/__init__.py`를 쓴다.

## GUI 수동 검증 절차

1. GUI Blender를 실행한다. `--background`를 쓰지 않는다.
2. `Preferences > Add-ons`에서 `Rust Blender CRUD MCP Bridge`를 활성화한다.
3. 3D View에서 `N`을 눌러 Sidebar를 열고 `MCP Bridge` 탭을 선택한다.
4. 정지 상태 확인: `Status: Stopped`, `Start MCP Bridge` 버튼.
5. `Start MCP Bridge` 클릭 후 확인:
   - `Status: Running (host:port)` 표시.
   - 토큰은 앞 10자와 `...`만 표시된다. 전체 64자 토큰이 보이면 실패.
   - `Stop MCP Bridge` 버튼 표시.
6. `Stop MCP Bridge` 클릭 후 `Status: Stopped`로 돌아가는지 확인한다.
7. 다시 시작한 뒤 MCP로 `scene_manage { "action": "new_scene" }`을 호출한다.
   - 패널이 계속 `Running`이고 브리지가 살아 있어야 한다.
   - 애드온이 비활성화되거나 브리지가 죽으면 `read_factory_settings` 회귀다.
8. `.blend` 파일 열기/저장 후에도 패널과 브리지가 유지되는지 확인한다.
9. Blender 재시작 후 애드온 활성화 상태와 패널 표시를 다시 확인한다.

## Orca computer-use로 확인할 때

전용 GUI 검증 드라이버(`scripts/gui_computer_use_driver.py`)와 프로젝트 검증 스킬(`.agents/skills/verify/SKILL.md`)을 사용한다.

```powershell
# 1. 환경 및 WinRT OCR 점검 (포그라운드 전환 없음)
python scripts/gui_computer_use_driver.py --doctor

# 2. 오프라인 positive / negative control 자가 검증 (포그라운드 전환 없음)
python scripts/gui_computer_use_driver.py --self-test

# 3. 실제 GUI Computer-Use 8단계 전수 실행 (사용자 포그라운드 동의 후)
python scripts/gui_computer_use_driver.py --execute-gui --allow-foreground --out-dir "$env:TEMP\blender-mcp-gui-cu-run"
```

- 드라이버는 임시 `APPDATA`, `BLENDER_USER_CONFIG`, `BLENDER_USER_SCRIPTS`, 임시 `BLENDER_PORT`, `BLENDER_MCP_INSTANCE_FILE`로 격리 실행해 사용자 Blender 프로필을 건드리지 않는다.
- 가로(0도)와 세로(270도 CCW) 2배 업스케일 WinRT OCR 단어 스팬으로 좌표 하드코딩 없이 버튼과 세로 `MCP Bridge` 탭을 찾고, 시각 오라클(상태, 10자 마스킹 토큰, 64자 누출 차단, ROI 픽셀 MAE 재그리기)과 프로토콜 오라클(`instance.json`, `blender-mcp.exe` JSON-RPC, TCP 상태)을 동시에 검증한다.
- 헤드리스 Blender 병렬 스위트와 동시에 실행하지 않는다.

## 실패 시 확인

| 증상 | 확인할 것 |
| --- | --- |
| 패널이 보이지 않음 | 애드온 활성화 여부, `bl_category` 값, Sidebar 탭 목록 |
| 토큰이 전체 노출됨 | `MCP_PT_BridgePanel.draw`의 `inst.token[:10]` |
| `new_scene` 후 브리지 정지 | `bridge/scene.py`의 `read_homefile(..., load_ui=False, use_factory_startup=True)` |
| Start 후 연결 실패 | `instance.json` 경로, 방화벽, 포트 충돌 |
