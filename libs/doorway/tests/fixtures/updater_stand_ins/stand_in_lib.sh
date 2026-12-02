# What the stand-ins for apt and dpkg share. A test's machine is the
# directory DW_TEST_ROOT names: `calls` records what each stand-in was run
# with, `installed` is the doorway's package as dpkg holds it, and `scenario`
# holds what the test has each step do.
root="${DW_TEST_ROOT:?}"
scenario="$root/scenario"

record() {
  printf '%s\n' "$*" >> "$root/calls"
}

# Step $1 was reached. The scenario may have the updater end there, as a
# machine that loses power does, or have the step wait until the test lets it
# go on. The wait ends by itself after a while, so a test that fails before it
# does so leaves no process behind.
reach() {
  if [ -e "$scenario/die-at-$1" ]; then
    rm -f "$scenario/die-at-$1"
    /bin/kill -s KILL -- "-$(cat "$root/updater-process-group")"
    exit 99
  fi
  if [ -e "$scenario/hold-at-$1" ]; then
    : > "$scenario/holding-at-$1"
    waits=0
    while [ -e "$scenario/hold-at-$1" ] && [ "$waits" -lt 600 ]; do
      sleep 0.05
      waits=$((waits + 1))
    done
  fi
}

# Have dpkg hold the doorway's package in the state $1 at the version $2. The
# doorway that was running is gone with its health line, and a package that is
# installed whole starts a doorway that says what the scenario has it say.
set_installed() {
  printf '%s \n%s\n' "$1" "$2" > "$root/installed.new"
  mv -f "$root/installed.new" "$root/installed"
  rm -f "$DW_UPDATE_HEALTH_FILE"
  if [ "$1" = ii ] && [ -e "$scenario/health-after/$2" ]; then
    cp "$scenario/health-after/$2" "$DW_UPDATE_HEALTH_FILE"
  fi
}

# Fail as the scenario has step $1 fail, saying what it has the step say.
fail_if_told() {
  if [ -e "$scenario/$1-says" ]; then
    cat "$scenario/$1-says"
    exit "$2"
  fi
}
