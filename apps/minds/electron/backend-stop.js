// Stopping the backend process tree: `uv run` and the Python backend under it.
//
// `uv run` forwards SIGTERM to the backend, but SIGKILL cannot be forwarded, so
// killing uv alone leaves the backend running, reparented to init. The backend
// is therefore spawned as the leader of a process group of its own, and the
// escalation kills that whole group. The SIGTERM still goes to uv alone: uv
// forwards it, so signalling the group too would deliver it to the backend twice.
//
// Windows has no process groups to signal, and `detached` there opens a console
// window instead, so it keeps the plain child signals.

const IS_PROCESS_GROUP_PLATFORM = process.platform !== 'win32';

// How long the backend gets after SIGKILL before the stop gives up waiting for its exit.
const POST_SIGKILL_WAIT_MS = 500;

/** The spawn options that make the backend the leader of its own process group. */
function backendSpawnOptions() {
  return { detached: IS_PROCESS_GROUP_PLATFORM };
}

function killBackendProcessTree(child, log) {
  if (!IS_PROCESS_GROUP_PLATFORM) {
    child.kill('SIGKILL');
    return;
  }
  try {
    process.kill(-child.pid, 'SIGKILL');
  } catch (err) {
    // ESRCH: every process in the group has already exited. EPERM: on macOS,
    // a group left with only zombies (uv exited, not yet reaped) refuses the signal.
    if (err.code !== 'ESRCH' && err.code !== 'EPERM') throw err;
    log(`[shutdown] Backend process group ${child.pid} had nothing left to kill (${err.code})`);
  }
}

/**
 * Stop a backend spawned with backendSpawnOptions(): SIGTERM to the child, and
 * SIGKILL to its whole process group if the child has not exited after graceMs.
 *
 * Resolves once the child has exited, or POST_SIGKILL_WAIT_MS after the SIGKILL
 * if it still has not. Resolves at once for a child that never started (a
 * failed spawn has no pid and emits no 'exit') or has already exited.
 */
function stopBackendProcessTree(child, { graceMs, log }) {
  return new Promise((resolve) => {
    if (child.pid === undefined || child.exitCode !== null || child.signalCode !== null) {
      log(`[shutdown] Backend is not running (exitCode=${child.exitCode}, signal=${child.signalCode}), nothing to stop`);
      resolve();
      return;
    }
    const startTime = Date.now();
    let pendingTimer = null;

    child.once('exit', (code, signal) => {
      clearTimeout(pendingTimer);
      log(`[shutdown] Backend exited after ${Date.now() - startTime}ms (code=${code}, signal=${signal})`);
      resolve();
    });

    log(`[shutdown] Sending SIGTERM to backend (PID ${child.pid})`);
    child.kill('SIGTERM');

    pendingTimer = setTimeout(() => {
      log(`[shutdown] Backend still alive after ${Date.now() - startTime}ms, sending SIGKILL to its process group`);
      killBackendProcessTree(child, log);
      pendingTimer = setTimeout(() => {
        log(`[shutdown] Backend did not exit after SIGKILL (${Date.now() - startTime}ms), giving up`);
        resolve();
      }, POST_SIGKILL_WAIT_MS);
    }, graceMs);
  });
}

module.exports = { backendSpawnOptions, stopBackendProcessTree };
