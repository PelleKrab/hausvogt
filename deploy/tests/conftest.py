import subprocess
from pathlib import Path

import pytest

DEPLOY_DIR = Path(__file__).resolve().parents[1]

MOCK_INSTALL_SH = """install() {
    local args=()
    while (( $# > 0 )); do
        case "$1" in
            -o|-g) shift 2 ;;
            *) args+=("$1"); shift ;;
        esac
    done
    command install "${args[@]}"
}"""


def render_app_template(text: str, app: str = "sidekick") -> str:
    """Render @APP@ and @LEGACY_ENV@ placeholders for a deploy template."""
    legacy_env = '"LOW_FOLDER=Folders/Sidekick Low" NOTES_FOLDER=Sidekick ' if app == "sidekick" else ""
    return text.replace("@APP@", app).replace("@LEGACY_ENV@", legacy_env)


def extract_run_lockdown_dev() -> str:
    text = (DEPLOY_DIR / "install.sh").read_text()
    start = text.index("run_lockdown_dev() {")
    end = text.index("\ninstall_driver=false", start)
    return text[start:end]


@pytest.fixture
def mock_install_sh() -> str:
    return MOCK_INSTALL_SH


@pytest.fixture
def render_template():
    return render_app_template


@pytest.fixture
def run_lockdown_dev(tmp_path: Path):
    """Run install.sh's run_lockdown_dev() in an isolated bash mock harness."""

    def _run(
        source_name: str,
        original_content: str,
        *,
        resolute_available: bool,
        resolute_pattern: str,
        groups: str = "dev adm docker",
        shipped_profile: bool = False,
    ):
        etc_apt = tmp_path / "etc" / "apt" / "sources.list.d"
        etc_apt.mkdir(parents=True)
        disabled = etc_apt / f"{source_name}.disabled"
        disabled.write_text(original_content)
        apparmor_dir = tmp_path / "etc" / "apparmor.d"
        if shipped_profile:
            apparmor_dir.mkdir(parents=True)
            (apparmor_dir / "rootlesskit").write_text(
                "profile rootlesskit /usr/bin/rootlesskit flags=(unconfined) {\n  userns,\n}\n")
            (apparmor_dir / "usr.bin.rootlesskit").write_text("/usr/bin/rootlesskit flags=(unconfined) {}\n")
        dev_home = tmp_path / "home" / "dev"
        dev_home.mkdir(parents=True)
        log_file = tmp_path / "calls.log"

        fn_src = extract_run_lockdown_dev()
        fn_src = fn_src.replace("/etc/apt/sources.list.d", str(etc_apt))
        fn_src = fn_src.replace("/etc/apparmor.d", str(apparmor_dir))

        harness = f"""
set -euo pipefail
LOG={str(log_file)!r}
RESOLUTE_OK={1 if resolute_available else 0}
apt-get() {{
    echo "apt-get $*" >> "$LOG"
    if [[ "$1" == "update" ]] && [[ "$RESOLUTE_OK" -eq 0 ]] && grep -q {resolute_pattern!r} {str(etc_apt / source_name)!r} 2>/dev/null; then
        return 1
    fi
    return 0
}}
apparmor_parser() {{ echo "apparmor_parser $*" >> "$LOG"; }}
gpasswd() {{ echo "gpasswd $*" >> "$LOG"; }}
id() {{
    if [[ "$1" == "-nG" ]]; then
        echo {groups!r}
    elif [[ "$1" == "-u" ]]; then
        echo "1000"
    fi
}}
getent() {{ echo "dev:x:1000:1000::{str(dev_home)}:/bin/bash"; }}
{MOCK_INSTALL_SH}
chown() {{ :; }}
runuser() {{
    echo "runuser $*" >> "$LOG"
    if [[ "$1" == "-u" && "$2" == "dev" && "$3" == "--" ]]; then
        shift 3
        "$@"
        return $?
    fi
    return 1
}}
docker() {{ echo "docker $*" >> "$LOG"; }}
{fn_src}
run_lockdown_dev true
"""
        res = subprocess.run(["bash", "-c", harness], capture_output=True, text=True, check=False)
        return res, etc_apt, apparmor_dir, dev_home, log_file

    return _run
