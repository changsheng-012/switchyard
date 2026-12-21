#!/usr/bin/env bash
# One-terminal launcher for Switchyard. Run on a lab Ubuntu VM.
# bash run_lab.sh --install    Install dependencies and run the complete lab.
# bash run_lab.sh              Rerun after installation.
# bash run_lab.sh --check      Run the offline checks without sudo.
set -Eeuo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
root=$PWD
controller_pid=
run_dir=

lab_error() {
    printf 'Lab stopped. %s\n' "$*" >&2
    exit 1
}

lab_finish() {
    local status=$?
    trap - EXIT INT TERM
    if [[ -n $controller_pid ]]; then
        # Never stop any other controller or clean unrelated Mininet sessions.
        kill -TERM "$controller_pid" 2>/dev/null || true
        wait "$controller_pid" 2>/dev/null || true
    fi
    if (( status != 0 )) && [[ -n $run_dir ]]; then
        printf 'The experiment did not finish. Check %s\n' "$run_dir" >&2
        if [[ -s $run_dir/controller.log ]]; then
            tail -n 12 "$run_dir/controller.log" >&2
        fi
    fi
    exit "$status"
}

trap lab_finish EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
(( $# <= 1 )) || lab_error "Use bash run_lab.sh [--install|--check]"
case "${1-}" in
    --help|-h) head -n 5 "$0"; exit 0 ;;
    --install|--check|'') ;;
    *) lab_error "Use bash run_lab.sh [--install|--check]" ;;
esac
for f in smart_switch.py setup_and_test.py benchmark_results.py \
         setup_ovs_queues.sh requirements.txt README.md workbench.py \
         model.py reports.py web/screen.html web/topology.svg web/style.css \
         web/icons.txt web/fonts/*.ttf; do
    [[ -s $f ]] || lab_error "Missing $f. Extract the entire ZIP first."
done
bash -n setup_ovs_queues.sh
python3 -B - <<'PY'
from pathlib import Path
for name in ("smart_switch.py", "setup_and_test.py", "benchmark_results.py",
             "model.py", "reports.py", "workbench.py"):
    compile(Path(name).read_text(encoding="utf-8"), name, "exec")
print("Project files found. Python and Bash syntax checks passed.")
PY
if [[ ${1-} == --check ]]; then
    python3 -B -m unittest discover -s tests
    echo "Offline checks only. No network test was run."
    exit 0
fi
(( EUID != 0 )) || lab_error "Run as your normal user. The script calls sudo."
command -v sudo >/dev/null || lab_error "Use Ubuntu with sudo access."
if [[ ${1-} == --install ]]; then
    command -v apt-get >/dev/null || lab_error "This installer targets Ubuntu."
    printf 'Installing lab packages and a Python environment in %s/.venv\n' "$root"
    sudo apt-get update
    sudo env DEBIAN_FRONTEND=noninteractive apt-get install -y \
        mininet openvswitch-switch iperf3 iproute2 iputils-ping ethtool \
        kmod telnet python3-venv python3-dev build-essential
    /usr/bin/python3 -m venv .venv
    .venv/bin/python -m pip install 'pip==24.3.1' 'setuptools==67.6.1' \
        'wheel==0.45.1' 'pbr==6.1.1'
    .venv/bin/python -m pip install --no-build-isolation \
        'eventlet==0.40.3' -r requirements.txt
    .venv/bin/python -m pip check
fi
[[ -x .venv/bin/python ]] || lab_error "Run bash run_lab.sh --install first."
for binary in ovs-vsctl ovs-ofctl mnexec iperf3 ss tc ethtool ping; do
    command -v "$binary" >/dev/null ||
        lab_error "Missing $binary. Try bash run_lab.sh --install."
done
/usr/bin/python3 -c 'from mininet.net import Mininet'
busy=$(ss -H -ltn 'sport = :6653')
[[ -z $busy ]] || lab_error "Port 6653 is busy. Close your earlier Ryu session."
sudo -v
for module in openvswitch sch_htb sch_netem; do
    sudo modprobe "$module" ||
        lab_error "$module unavailable. Check kernel support on the lab VM."
done
sudo service openvswitch-switch start
sudo ovs-vsctl --timeout=8 show >/dev/null
chmod +x setup_ovs_queues.sh
mkdir -p runs
run_dir=$(mktemp -d "$root/runs/$(date +%Y%m%d-%H%M%S)-XXXX")
printf 'This run will be stored in %s\n' "$run_dir"
echo '[1/3] Starting Ryu on the loopback interface'
NO_COLOR=1 .venv/bin/python -u smart_switch.py >"$run_dir/controller.log" 2>&1 &
controller_pid=$!
ready=0
for ((i=0; i<100; i++)); do
    kill -0 "$controller_pid" 2>/dev/null || lab_error "Ryu exited early."
    if ss -H -ltnp 'sport = :6653' | grep -Fq "pid=$controller_pid,"; then
        ready=1
        break
    fi
    sleep 0.2
done
(( ready )) || lab_error "Ryu did not start listening within 20 seconds."

# Each Python test owns the creation, queue setup and teardown of its network.
# A fresh result directory also keeps earlier reports intact on failure.
cd -- "$run_dir"
echo '[2/3] Running the original split-path demonstration'
sudo /usr/bin/python3 -B -u "$root/setup_and_test.py" --no-cli 2>&1 |
    tee demonstration.log
echo '[3/3] Running three pairs with both flows going to h2'
sudo /usr/bin/python3 -B -u "$root/benchmark_results.py" 2>&1 |
    tee benchmark.log
[[ -s benchmark_output.txt ]] || lab_error "The measurement report is missing."
/usr/bin/python3 -B "$root/workbench.py" --report "$run_dir/benchmark_output.txt"
printf '\nCompleted. Open %s/report.html for the comparison\n' "$run_dir"
printf 'The controller log is in %s/controller.log\n' "$run_dir"
