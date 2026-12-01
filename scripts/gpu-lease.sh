# Source from llm-up so the model inherits the open per-device lock descriptors.
# The allocator lock is held only while selecting and reserving a set of cards.
reserve_gpus() {
  local count=$1 guard_fd device_fd gpu
  local lock_dir="${QWEN_GPU_LEASE_DIR:-/data/Users/zrh/run/llm/gpu-leases}"
  local -a cards
  mkdir -p -- "$lock_dir" || return 1
  exec {guard_fd}>>"$lock_dir/allocator.lock" || return 1
  flock -x "$guard_fd" || return 1
  GPUS=$("$SCRIPT_DIR/llm-select-gpus" "$@") || return 1
  IFS=',' read -r -a cards <<< "$GPUS"
  (( ${#cards[@]} == count )) || return 1
  for gpu in "${cards[@]}"; do
    exec {device_fd}>>"$lock_dir/$gpu.lock" || return 1
    flock -xn "$device_fd" || return 1
  done
  exec {guard_fd}>&-
}
