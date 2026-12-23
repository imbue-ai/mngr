// Making a workspace, and the first run that leads to it: the create form in
// each of its presets and failures, the template and app-install steppers,
// the creating page through a build and its endings, the first-run sign-in
// page, and the workspace AI-key dialog.

import type { AiKeysContext } from "../../../models/aiKeys";
import type {
  CreateAccountOption,
  CreateAttemptDetail,
  CreateAttemptRequestSummary,
  CreateFormDefaults,
  CreateRetryPrefill,
  LiveCreateAttemptDetail,
} from "../../../models/create";
import type { OperationProgress } from "../../../models/progress";
import type { WorkspaceKey } from "../../connector/workspaceKeys";
import type { CreateOperationStatus } from "../../desktop/lifecycle/createOperation";
import type { UiRouteAccountResponse, UiSnapshot } from "../../../generated/ui";
import type { CannedAnswer, RouteTable, StreamTable } from "../fakeBackend";
import { ACCOUNT, ACCOUNT_ID, RESEARCH, baseSnapshot, workspace } from "../fixtures";
import { DEVICE_ACCOUNT_ID } from "../../deviceAccount";
import type { Scenario, Surface } from "../scenario";

const CREATE = `/account/${ACCOUNT_ID}/create`;
const TEMPLATE_LINK = "git_url=https%3A%2F%2Fgithub.com%2Fhollis-lab%2Frecipe-box&branch=main";
const APP_LINK = "git_url=https%3A%2F%2Fgithub.com%2Fhollis-lab%2Fhabit-tracker";
const ATTEMPT_ID = "create-attempt-0d3f9a21";
const CREATING = `/creating/${ATTEMPT_ID}`;
const AI_KEYS = `/settings/ai-keys?workspace=${RESEARCH.host_id}`;

const FIRST_RUN_SEED = { is_onboarding_complete: false };

/** A browser sign-in's start and poll answers (models/webLogin.ts reads these shapes; they are not exported). */
interface WebLoginStartAnswer {
  flow_id: string;
  is_already_running: boolean;
  login_url: string | null;
}
interface WebLoginStatusAnswer {
  state: "waiting" | "finishing" | "done" | "error";
  login_url?: string | null;
  user_id?: string | null;
  email?: string | null;
  active_workspace_count?: number | null;
  error?: string | null;
}

/** What adding an app to a workspace answers (models/appInstall.ts reads `message`, or a refusal's `error`). */
interface AppInstallAnswer {
  message?: string;
  error?: string;
}

/** The live name check's answer (CreatePage.ts reads `available`; false means taken). */
interface HostNameAvailability {
  available: boolean;
}

/** What the create front door answers: the accepted attempt, or a refusal (form-model.ts's normalizeCreateApiError). */
interface CreateAccepted {
  operation_id: string;
}
interface CreateRefusal {
  error: string;
  field?: string;
}

function ok<T>(body: T, status = 200): CannedAnswer {
  return { status, body };
}

// --- The create form's options --------------------------------------------------------------------------------

const SIGNED_IN_ACCOUNT: CreateAccountOption = {
  user_id: ACCOUNT_ID,
  email: ACCOUNT.email,
  state: "SIGNED_IN",
  is_connection_owner_eligible: true,
  is_master_password_set: true,
  is_master_password_declined_for_local_backups: false,
};

const FORM_DEFAULTS: CreateFormDefaults = {
  account: SIGNED_IN_ACCOUNT,
  launch_modes: ["IMBUE_CLOUD", "LIMA", "DOCKER"],
  selected_launch_mode: "IMBUE_CLOUD",
  docker_runtimes: ["RUNC", "RUNSC"],
  selected_docker_runtime: "RUNSC",
  backup_providers: ["IMBUE_CLOUD", "API_KEY", "CONFIGURE_LATER"],
  selected_backup_provider: "IMBUE_CLOUD",
  region_options_by_launch_mode: { IMBUE_CLOUD: ["US-EAST-VA", "US-WEST-OR"] },
  region_selected_by_launch_mode: { IMBUE_CLOUD: "US-WEST-OR" },
  instance_types_by_backend: {
    aws: [
      ["t3.large", "t3.large (2 vCPU, 8 GB)"],
      ["t3.xlarge", "t3.xlarge (4 vCPU, 16 GB)"],
    ],
  },
  default_instance_type_by_backend: { aws: "t3.large" },
  machine_size_defaults_by_launch_mode: {
    DOCKER: { cpu_count: 4, memory_gb: 8, disk_gb: null },
    LIMA: { cpu_count: 2, memory_gb: 4, disk_gb: 100 },
    MODAL: { cpu_count: 2, memory_gb: 4, disk_gb: null },
    AWS: { cpu_count: null, memory_gb: null, disk_gb: 50 },
  },
  cloud_accounts: [
    {
      name: "aws-personal",
      alias: "Personal AWS",
      backend: "aws",
      region: "us-west-2",
      owner_user_id: ACCOUNT_ID,
      is_region_pinned: true,
    },
  ],
  connection_backends: [
    { name: "aws", label: "AWS", is_region_pinned: true, is_local_profile_supported: true },
    { name: "gcp", label: "GCP", is_region_pinned: true, is_local_profile_supported: false },
    { name: "azure", label: "Azure", is_region_pinned: true, is_local_profile_supported: true },
    { name: "modal", label: "Modal", is_region_pinned: false, is_local_profile_supported: true },
  ],
  git_url: "https://github.com/imbue-ai/default-workspace-template.git",
  branch: "minds-v0.6.2",
  color: "#2f5d50",
  prefill: null,
  local_prerequisites: [
    { key: "DOCKER", is_available: true, summary: "Docker is running.", install_command: "", docs_url: "" },
    { key: "RUNSC", is_available: true, summary: "gVisor is installed.", install_command: "", docs_url: "" },
    { key: "LIMA", is_available: true, summary: "Lima is installed.", install_command: "", docs_url: "" },
  ],
  local_launch_mode: "DOCKER",
};

const NOTHING_LOCAL_INSTALLED: CreateFormDefaults = {
  ...FORM_DEFAULTS,
  local_prerequisites: [
    {
      key: "DOCKER",
      is_available: false,
      summary: "Docker isn't installed on this computer.",
      install_command: "brew install --cask docker",
      docs_url: "https://docs.docker.com/desktop/setup/install/mac-install/",
    },
    {
      key: "RUNSC",
      is_available: false,
      summary: "gVisor needs Docker first.",
      install_command: "",
      docs_url: "https://gvisor.dev/docs/user_guide/install/",
    },
    {
      key: "LIMA",
      is_available: false,
      summary: "Lima isn't installed on this computer.",
      install_command: "brew install lima",
      docs_url: "https://lima-vm.io/docs/installation/",
    },
  ],
};

const NO_MASTER_PASSWORD: CreateFormDefaults = {
  ...FORM_DEFAULTS,
  account: { ...SIGNED_IN_ACCOUNT, is_master_password_set: false },
};

const SIGNED_OUT: CreateFormDefaults = { ...FORM_DEFAULTS, account: null, cloud_accounts: [] };

/** A window on this computer's own account, with no Imbue account signed in. */
function signedOutWorld(base: UiSnapshot): UiSnapshot {
  return {
    ...baseSnapshot([]),
    accounts: { ...base.accounts, account_id: DEVICE_ACCOUNT_ID, has_accounts: false, accounts: [] },
  };
}

/** A window on Maya's account after she signed out of it here. */
function accountSignedOut(base: UiSnapshot): UiSnapshot {
  return {
    ...base,
    accounts: { ...base.accounts, has_accounts: false, accounts: [], signed_out_accounts: [ACCOUNT] },
  };
}

const SIGNED_OUT_CREATE = `/account/${DEVICE_ACCOUNT_ID}/create`;

const NO_CONNECTIONS: CreateFormDefaults = { ...FORM_DEFAULTS, cloud_accounts: [] };

const RETRY_PREFILL: CreateRetryPrefill = {
  git_url: "https://github.com/hollis-lab/recipe-box.git",
  branch: "main",
  host_name: "Recipe box",
  launch_mode: "IMBUE_CLOUD",
  docker_runtime: "RUNSC",
  backup_provider: "IMBUE_CLOUD",
  backup_api_key_env: "",
  region: "US-WEST-OR",
  cloud_account: "",
  instance_type: "",
  cpu_count: null,
  memory_gb: null,
  disk_gb: null,
  color: "#8a5a2b",
  unavailable_reason: "",
};

function formDefaults(defaults: CreateFormDefaults): RouteTable {
  return { "GET /ui/api/create/form-defaults": ok(defaults) };
}

// --- A create attempt ------------------------------------------------------------------------------------------

const REQUEST_SUMMARY: CreateAttemptRequestSummary = {
  display_name: "Recipe box",
  launch_mode: "IMBUE_CLOUD",
  cloud_account: "",
  cloud_account_alias: "",
  cloud_account_backend_label: "",
  backup_provider: "IMBUE_CLOUD",
  region: "US-WEST-OR",
  instance_type: "",
  cpu_count: null,
  memory_gb: null,
  disk_gb: null,
  repository: "https://github.com/imbue-ai/default-workspace-template.git",
  branch: "minds-v0.6.2",
};

const LOCAL_REQUEST_SUMMARY: CreateAttemptRequestSummary = {
  ...REQUEST_SUMMARY,
  launch_mode: "DOCKER",
  cpu_count: 4,
  memory_gb: 8,
};

function liveDetail(isFirstWorkspace: boolean): CreateAttemptDetail {
  const live: LiveCreateAttemptDetail = {
    is_first_workspace: isFirstWorkspace,
    account_id: ACCOUNT_ID,
    workspace_name: "Recipe box",
    provider_label: "Imbue Cloud",
    is_remote: true,
    request: REQUEST_SUMMARY,
  };
  return { kind: "live", live, record: null };
}

function failedRecord(
  errorKind: string,
  error: string,
  overrides: Partial<NonNullable<CreateAttemptDetail["record"]>> = {},
): CreateAttemptDetail {
  return {
    kind: "record",
    live: null,
    record: {
      is_first_workspace: false,
      account_id: ACCOUNT_ID,
      state: "failed",
      workspace_name: "Recipe box",
      error,
      error_kind: errorKind,
      quota_refusal: null,
      provider_remediation: null,
      log_tail: [
        "Cloning https://github.com/hollis-lab/recipe-box.git",
        "Checking out main",
        "Provisioning a machine in US-WEST-OR",
        error,
      ],
      provider_label: "Imbue Cloud",
      request: REQUEST_SUMMARY,
      retry_unavailable_reason: "",
      ...overrides,
    },
  };
}

function progress(percent: number, label: string, remaining: string, isOverAMinuteLeft: boolean): OperationProgress {
  const steps: OperationProgress["steps"] = [
    { step_id: "clone", label: "Getting the template", status: percent > 15 ? "DONE" : "RUNNING" },
    { step_id: "machine", label: "Starting a machine", status: percent > 60 ? "DONE" : percent > 15 ? "RUNNING" : "PENDING" },
    { step_id: "ready", label: "Waiting for the workspace", status: percent > 60 ? "RUNNING" : "PENDING" },
  ];
  return {
    percent,
    percent_cap: Math.min(percent + 20, 99),
    // Held still, so a screenshot taken any time later shows the same bar.
    percent_per_second: 0,
    remaining_text: remaining,
    is_over_a_minute_left: isOverAMinuteLeft,
    current_label: label,
    steps,
  };
}

const CREATE_LOG_STREAM = "/api/v1/workspaces/operations/create/*/logs";

/** What the create's log stream has said so far: one frame per line, as the backend sends them. */
const CREATE_LOG_LINES: StreamTable = {
  [CREATE_LOG_STREAM]: [
    "Cloning https://github.com/imbue-ai/default-workspace-template.git (minds-v0.6.2)",
    "Checked out minds-v0.6.2 at 4e1c0a7",
    "Requesting a machine in US-WEST-OR",
    "Machine m-81f2 is booting",
    "Pulling workspace image (412 MB)",
    "Starting services: shell, chat, files",
  ].map((log) => JSON.stringify({ log })),
};

function creatingAnswers(detail: CreateAttemptDetail, status: CreateOperationStatus | null): RouteTable {
  return {
    "GET /ui/api/create/attempts/*": ok(detail),
    "GET /api/v1/workspaces/operations/create/*": status === null ? "pending" : ok(status),
  };
}

/** The home list with the attempt's own row, as the workspaces frame lists an attempt until it has a workspace. */
function withAttemptRow(state: string): (base: UiSnapshot) => UiSnapshot {
  const row = workspace({
    id: ATTEMPT_ID,
    name: "Recipe box",
    accent: "#8a5a2b",
    host_id: "",
    liveness: "",
    supports_shutdown: false,
    create_attempt_state: state,
  });
  return (base) => ({
    ...base,
    workspaces: { ...base.workspaces, workspaces: [...base.workspaces.workspaces, row] },
  });
}

function creatingScenario(
  id: string,
  label: string,
  detail: CreateAttemptDetail,
  status: CreateOperationStatus | null,
  extra: Partial<Scenario> = {},
): Scenario {
  return {
    id,
    group: "Creating",
    label,
    route: CREATING,
    snapshot: withAttemptRow(detail.record?.state ?? "creating"),
    answers: creatingAnswers(detail, status),
    streams: CREATE_LOG_LINES,
    ...extra,
  };
}

function failedScenario(id: string, label: string, errorKind: string, error: string, note?: string): Scenario {
  return creatingScenario(id, label, failedRecord(errorKind, error), null, note === undefined ? {} : { note });
}

// --- Driving the page into a state -----------------------------------------------------------------------------

/** The element `selector` names, once the page has drawn it. */
async function whenDrawn(selector: string): Promise<HTMLElement> {
  for (let waited = 0; waited < 5000; waited += 50) {
    const element = document.querySelector<HTMLElement>(selector);
    if (element !== null) return element;
    await new Promise((resolve) => setTimeout(resolve, 50));
  }
  throw new Error(`The prototype waited for ${selector}, which the page never drew.`);
}

/** Once Mithril has drawn what the last event changed: its redraws wait for the next frame. */
function afterRedraw(): Promise<void> {
  return new Promise((resolve) => requestAnimationFrame(() => setTimeout(resolve, 0)));
}

async function click(selector: string): Promise<void> {
  (await whenDrawn(selector)).click();
}

async function choose(selector: string, value: string): Promise<void> {
  const select = (await whenDrawn(selector)) as HTMLSelectElement;
  select.value = value;
  select.dispatchEvent(new Event("change", { bubbles: true }));
}

async function type(selector: string, text: string): Promise<void> {
  const input = (await whenDrawn(selector)) as HTMLInputElement;
  input.value = text;
  input.dispatchEvent(new Event("input", { bubbles: true }));
}

/** Click the button whose label starts with `label`, once the page has drawn it. */
function clickingButton(label: string): () => Promise<void> {
  return async () => {
    for (let waited = 0; waited < 5000; waited += 50) {
      const button = [...document.querySelectorAll<HTMLButtonElement>("button")].find((candidate) =>
        candidate.textContent?.trim().startsWith(label),
      );
      if (button !== undefined) {
        button.click();
        return;
      }
      await new Promise((resolve) => setTimeout(resolve, 50));
    }
    throw new Error(`The prototype waited for a button labeled ${label}, which the page never drew.`);
  };
}

function clicking(...selectors: string[]): () => Promise<void> {
  return async () => {
    for (const selector of selectors) await click(selector);
  };
}

// --- First run -------------------------------------------------------------------------------------------------

const FLOW_ID = "flow-7c1e";

function signInAnswers(status: WebLoginStatusAnswer): RouteTable {
  const start: WebLoginStartAnswer = { flow_id: FLOW_ID, is_already_running: false, login_url: null };
  return {
    "POST /auth/api/web-login/start": ok(start),
    "GET /auth/api/web-login/status/*": ok(status),
  };
}

/** Signed in as Maya, who has no workspaces yet: the page starts her first one. */
const SIGNED_IN_FIRST: WebLoginStatusAnswer = {
  state: "done",
  user_id: ACCOUNT_ID,
  email: ACCOUNT.email,
  active_workspace_count: 0,
};

function firstRunScenario(id: string, label: string, extra: Partial<Scenario> = {}): Scenario {
  return {
    id,
    group: "First run",
    label,
    route: "/start",
    seed: FIRST_RUN_SEED,
    snapshot: () => baseSnapshot([]),
    ...extra,
  };
}

// --- AI keys ---------------------------------------------------------------------------------------------------

const AI_KEYS_CONTEXT: AiKeysContext = {
  workspace_id: RESEARCH.id,
  workspace_display_name: RESEARCH.name,
  account_id: ACCOUNT_ID,
  account_email: ACCOUNT.email,
  error_message: "",
};

const MINTED_KEY: WorkspaceKey = { base_url: "https://llm.imbue.example/v1", key: "sk-imbue-4f1d9c2e7a" };

function aiKeysScenario(id: string, label: string, extra: Partial<Scenario> = {}): Scenario {
  return { id, group: "AI keys", label, route: AI_KEYS, ...extra };
}

// --- The surface -----------------------------------------------------------------------------------------------

export const CREATE_SURFACE: Surface = {
  answers: {
    ...formDefaults(FORM_DEFAULTS),
    "GET /api/v1/desktop/host-name-available": ok<HostNameAvailability>({ available: true }),
    "GET /ui/api/windows/route-account": ok<UiRouteAccountResponse>({ account_id: ACCOUNT_ID }),
    "GET /ui/api/ai-keys": ok(AI_KEYS_CONTEXT),
    "POST /ui/api/onboarding/consent": ok({}),
    "POST /ui/api/onboarding/complete": ok({}),
  },
  scenarios: [
    // The create form.
    { id: "create-default", group: "Create", label: "Imbue Cloud (default)", route: CREATE },
    {
      id: "create-loading",
      group: "Create",
      label: "Loading the options",
      route: CREATE,
      answers: { "GET /ui/api/create/form-defaults": "pending" },
    },
    {
      id: "create-load-failed",
      group: "Create",
      label: "Options failed to load",
      route: CREATE,
      answers: { "GET /ui/api/create/form-defaults": ok({ error: "Internal error" }, 500) },
    },
    {
      id: "create-local",
      group: "Create",
      label: "This computer",
      route: CREATE,
      afterStart: clicking('[data-preset="local"]'),
    },
    {
      id: "create-local-missing",
      group: "Create",
      label: "This computer, nothing installed",
      note: "The prerequisite notice under the presets, with install commands.",
      route: CREATE,
      answers: formDefaults(NOTHING_LOCAL_INSTALLED),
      afterStart: clicking('[data-preset="local"]'),
    },
    {
      id: "create-own-cloud",
      group: "Create",
      label: "Your own cloud",
      route: CREATE,
      afterStart: clicking('[data-preset="own-cloud"]'),
    },
    {
      id: "create-own-cloud-none",
      group: "Create",
      label: "Your own cloud, no connection yet",
      route: CREATE,
      answers: formDefaults(NO_CONNECTIONS),
      afterStart: clicking('[data-preset="own-cloud"]'),
    },
    {
      id: "create-advanced",
      group: "Create",
      label: "Advanced settings",
      route: CREATE,
      afterStart: clicking("#toggle-advanced"),
    },
    {
      id: "create-advanced-lima",
      group: "Create",
      label: "Advanced, Lima selected",
      note: "Machine size row with CPU, memory and disk.",
      route: CREATE,
      afterStart: async () => {
        await click("#toggle-advanced");
        await choose("#launch_mode", "LIMA");
      },
    },
    {
      id: "create-advanced-docker",
      group: "Create",
      label: "Advanced, Docker selected",
      note: "The runtime row appears.",
      route: CREATE,
      afterStart: async () => {
        await click("#toggle-advanced");
        await choose("#launch_mode", "DOCKER");
      },
    },
    {
      id: "create-advanced-connection",
      group: "Create",
      label: "Advanced, AWS connection selected",
      note: "Instance type and the connection's region note.",
      route: CREATE,
      afterStart: async () => {
        await click("#toggle-advanced");
        await choose("#launch_mode", "CONNECTION:aws-personal");
      },
    },
    {
      id: "create-connection-modal",
      group: "Create",
      label: "Add a cloud connection",
      route: CREATE,
      afterStart: async () => {
        await click("#toggle-advanced");
        await choose("#launch_mode", "ADD:gcp");
      },
    },
    {
      id: "create-signed-out",
      group: "Create",
      label: "No account (this computer only)",
      route: SIGNED_OUT_CREATE,
      seed: { account_id: DEVICE_ACCOUNT_ID },
      snapshot: signedOutWorld,
      answers: formDefaults(SIGNED_OUT),
    },
    {
      id: "create-signed-out-submit",
      group: "Create",
      label: "Account signed out, creating on Imbue Cloud",
      note: "Create on Imbue Cloud in a signed-out account's window asks for the browser sign-in first.",
      route: CREATE,
      snapshot: accountSignedOut,
      answers: {
        ...formDefaults(SIGNED_OUT),
        "POST /auth/api/web-login/start": ok<WebLoginStartAnswer>({
          flow_id: "flow-7c1e",
          is_already_running: false,
          login_url: null,
        }),
        "GET /auth/api/web-login/status/*": ok<WebLoginStatusAnswer>({ state: "waiting" }),
      },
      afterStart: clicking("#create-submit"),
    },
    {
      id: "create-master-password",
      group: "Create",
      label: "Master password question",
      note: "Raised by a local create with backups, under an account with no master password.",
      route: CREATE,
      answers: formDefaults(NO_MASTER_PASSWORD),
      afterStart: clicking('[data-preset="local"]', "#create-submit"),
    },
    {
      id: "create-retry",
      group: "Create",
      label: "Retry of a failed attempt",
      route: `${CREATE}?retry=${ATTEMPT_ID}`,
      answers: formDefaults({ ...FORM_DEFAULTS, prefill: RETRY_PREFILL }),
    },
    {
      id: "create-retry-unavailable",
      group: "Create",
      label: "Retry whose connection is gone",
      route: `${CREATE}?retry=${ATTEMPT_ID}`,
      answers: formDefaults({
        ...FORM_DEFAULTS,
        prefill: {
          ...RETRY_PREFILL,
          launch_mode: "CONNECTION:aws-old",
          unavailable_reason: "The AWS connection this workspace was set up with has been removed.",
        },
      }),
    },
    {
      id: "create-invalid-name",
      group: "Create",
      label: "Name fails the form's check",
      route: CREATE,
      afterStart: async () => {
        await click("#toggle-advanced");
        await type("#host_name", "Research desk");
      },
    },
    {
      id: "create-name-in-use",
      group: "Create",
      label: "Name already in use",
      note: "The live name check, as the name is typed.",
      route: CREATE,
      answers: { "GET /api/v1/desktop/host-name-available": ok<HostNameAvailability>({ available: false }) },
      afterStart: async () => {
        await click("#toggle-advanced");
        await type("#host_name", "research-desk");
      },
    },
    {
      id: "create-name-taken",
      group: "Create",
      label: "Name refused by the server",
      note: "A field error from the server, shown on the name in the advanced view.",
      route: CREATE,
      answers: {
        "POST /api/v1/workspaces": ok<CreateRefusal>(
          { error: "You already have a workspace named research-desk.", field: "host_name" },
          400,
        ),
      },
      afterStart: async () => {
        await click("#toggle-advanced");
        await type("#host_name", "research-desk");
        await click("#create-submit");
      },
    },
    {
      id: "create-submit-failed",
      group: "Create",
      label: "Create refused",
      route: CREATE,
      answers: { "POST /api/v1/workspaces": ok<CreateRefusal>({ error: "Imbue Cloud is unavailable right now." }, 503) },
      afterStart: clicking("#create-submit"),
    },
    {
      id: "create-submitting",
      group: "Create",
      label: "Submitting",
      route: CREATE,
      answers: { "POST /api/v1/workspaces": "pending" },
      afterStart: clicking("#create-submit"),
    },

    // Creating from a template, and installing an app.
    {
      id: "create-template",
      group: "Template and app links",
      label: "Template: new or existing",
      route: `/account/${ACCOUNT_ID}/create/template?${TEMPLATE_LINK}`,
    },
    {
      id: "create-template-new",
      group: "Template and app links",
      label: "Template: new workspace, where to run",
      route: `/account/${ACCOUNT_ID}/create/template?${TEMPLATE_LINK}`,
      afterStart: clickingButton("Create a new workspace"),
    },
    {
      id: "create-template-confirm",
      group: "Template and app links",
      label: "Template: confirm and create",
      route: `/account/${ACCOUNT_ID}/create/template?${TEMPLATE_LINK}`,
      afterStart: async () => {
        await clickingButton("Create a new workspace")();
        await click('[data-preset="remote"]');
      },
    },
    {
      id: "create-template-existing",
      group: "Template and app links",
      label: "Template: add to an existing workspace",
      route: `/account/${ACCOUNT_ID}/create/template?${TEMPLATE_LINK}`,
      afterStart: clickingButton("Add to an existing workspace"),
    },
    {
      id: "create-install",
      group: "Template and app links",
      label: "App: new or existing",
      route: `/account/${ACCOUNT_ID}/install?${APP_LINK}`,
    },
    {
      id: "create-install-new",
      group: "Template and app links",
      label: "App: new workspace with it",
      route: `/account/${ACCOUNT_ID}/install?${APP_LINK}`,
      afterStart: clickingButton("Create a new workspace with this app"),
    },
    {
      id: "create-install-existing",
      group: "Template and app links",
      label: "App: add to a workspace",
      route: `/account/${ACCOUNT_ID}/install?${APP_LINK}`,
      afterStart: clickingButton("Add to a workspace"),
    },
    {
      id: "create-install-adding",
      group: "Template and app links",
      label: "App: adding to a workspace",
      route: `/account/${ACCOUNT_ID}/install?${APP_LINK}`,
      answers: { "POST /ui/api/apps/install": "pending" },
      afterStart: async () => {
        await clickingButton("Add to a workspace")();
        await click('input[type="checkbox"]');
        // The rows take clicks from the redraw that follows the tick.
        await afterRedraw();
        await click(`[data-app-target="${RESEARCH.id}"]`);
      },
    },
    {
      id: "create-install-added",
      group: "Template and app links",
      label: "App: added",
      route: `/account/${ACCOUNT_ID}/install?${APP_LINK}`,
      answers: { "POST /ui/api/apps/install": ok<AppInstallAnswer>({ message: "Habit tracker is installed. Its setup chat is open in Research desk." }) },
      afterStart: async () => {
        await clickingButton("Add to a workspace")();
        await click('input[type="checkbox"]');
        // The rows take clicks from the redraw that follows the tick.
        await afterRedraw();
        await click(`[data-app-target="${RESEARCH.id}"]`);
      },
    },
    {
      id: "create-install-failed",
      group: "Template and app links",
      label: "App: could not be added",
      note: "The installer's own words are behind See details.",
      route: `/account/${ACCOUNT_ID}/install?${APP_LINK}`,
      answers: { "POST /ui/api/apps/install": ok<AppInstallAnswer>({ error: "The app\u2019s installer exited with an error." }, 500) },
      afterStart: async () => {
        await clickingButton("Add to a workspace")();
        await click('input[type="checkbox"]');
        // The rows take clicks from the redraw that follows the tick.
        await afterRedraw();
        await click(`[data-app-target="${RESEARCH.id}"]`);
      },
    },

    // The creating page.
    creatingScenario("creating-loading", "Loading the attempt", liveDetail(false), null, {
      answers: { "GET /ui/api/create/attempts/*": "pending" },
    }),
    creatingScenario("creating-first-start", "First workspace, starting", liveDetail(true), {
      status: "INITIALIZING",
      progress: progress(4, "Getting the template", "", false),
    }),
    creatingScenario("creating-first-long", "First workspace, minutes left", liveDetail(true), {
      status: "CREATING_WORKSPACE",
      progress: progress(38, "Starting a machine", "About 3 minutes left", true),
    }),
    creatingScenario("creating-later", "Another workspace, halfway", liveDetail(false), {
      status: "CREATING_WORKSPACE",
      progress: progress(55, "Starting a machine", "Less than a minute left", false),
    }),
    creatingScenario(
      "creating-details",
      "Details open",
      liveDetail(false),
      { status: "WAITING_FOR_READY", progress: progress(82, "Waiting for the workspace", "", false) },
      {
        afterStart: clickingButton("Show details"),
      },
    ),
    creatingScenario(
      "creating-live-failed",
      "Failed while watching",
      liveDetail(false),
      { status: "FAILED", error: "fatal: repository not found", error_kind: "GIT_REF_NOT_FOUND" },
    ),
    failedScenario(
      "creating-failed-unknown",
      "Failed, unrecognised error",
      "",
      "Traceback: ProvisioningError: machine exited with status 137",
    ),
    failedScenario("creating-failed-name", "Failed, name taken", "NAME_TAKEN", "A workspace named Recipe box exists."),
    failedScenario(
      "creating-failed-git-auth",
      "Failed, GitHub sign-in needed",
      "GITHUB_AUTH_REQUIRED",
      "fatal: could not read Username for 'https://github.com'",
    ),
    failedScenario(
      "creating-failed-capacity",
      "Failed, no cloud capacity",
      "NO_CLOUD_CAPACITY",
      "No capacity in US-WEST-OR",
    ),
    failedScenario(
      "creating-failed-client-old",
      "Failed, app too old",
      "CLIENT_TOO_OLD",
      "Client version 0.6.2 is below the minimum 0.7.0",
      "The sure fix (Update Imbue Studio) leads the actions.",
    ),
    failedScenario(
      "creating-failed-sign-in",
      "Failed, signed out of Imbue Cloud",
      "IMBUE_CLOUD_SIGN_IN_REQUIRED",
      "401 Unauthorized",
    ),
    failedScenario("creating-failed-waitlist", "Failed, on the waitlist", "WAITLISTED", "Account is waitlisted"),
    creatingScenario(
      "creating-failed-quota",
      "Failed, plan limit",
      failedRecord("QUOTA_EXCEEDED", "Quota exceeded: max_remote_workspaces", {
        quota_refusal: { entitlement: "max_remote_workspaces", limit: 3 },
      }),
      null,
    ),
    creatingScenario(
      "creating-failed-provider",
      "Failed, Docker not running",
      failedRecord("PROVIDER_UNAVAILABLE", "Cannot connect to the Docker daemon", {
        provider_label: "Docker",
        provider_remediation: "start Docker",
        request: LOCAL_REQUEST_SUMMARY,
      }),
      null,
    ),
    failedScenario(
      "creating-failed-outcome-unknown",
      "Failed, outcome unknown",
      "OUTCOME_UNKNOWN",
      "Lost contact with the machine during setup",
    ),
    creatingScenario(
      "creating-interrupted",
      "Interrupted",
      failedRecord("", "", { state: "interrupted", error: null, error_kind: null, log_tail: [] }),
      null,
    ),
    creatingScenario(
      "creating-interrupted-unavailable",
      "Interrupted, cannot retry",
      failedRecord("", "", {
        state: "interrupted",
        error: null,
        error_kind: null,
        log_tail: [],
        retry_unavailable_reason: "The AWS connection this workspace was set up with has been removed.",
      }),
      null,
    ),

    // The first run.
    firstRunScenario("firstrun-start", "Sign in"),
    firstRunScenario("firstrun-signing-in", "Waiting on the browser sign-in", {
      answers: signInAnswers({ state: "waiting", login_url: "https://accounts.imbue.example/login?flow=7c1e" }),
      afterStart: clicking("#start-sign-in"),
    }),
    firstRunScenario("firstrun-sign-in-failed", "Browser sign-in failed", {
      answers: signInAnswers({ state: "error", error: "The sign-in was canceled in the browser." }),
      afterStart: clicking("#start-sign-in"),
    }),
    firstRunScenario("firstrun-setting-up", "Signed in, setting up", {
      note: "The welcome, while the first workspace's create is sent.",
      answers: { ...signInAnswers(SIGNED_IN_FIRST), "POST /api/v1/workspaces": "pending" },
      afterStart: clicking("#start-sign-in"),
    }),
    firstRunScenario("firstrun-landing", "Signed in, checking for workspaces", {
      answers: {
        ...signInAnswers({ ...SIGNED_IN_FIRST, active_workspace_count: null }),
        "GET /ui/api/onboarding/signin-landing": "pending",
      },
      afterStart: clicking("#start-sign-in"),
    }),
    firstRunScenario("firstrun-backups-question", "Signed in, master password question", {
      note: "A first workspace on this computer, under an account with no master password.",
      answers: {
        ...signInAnswers(SIGNED_IN_FIRST),
        ...formDefaults({ ...NO_MASTER_PASSWORD, is_first_run_local: true }),
      },
      afterStart: clicking("#start-sign-in"),
    }),
    firstRunScenario("firstrun-refused", "Signed in, create refused", {
      answers: {
        ...signInAnswers(SIGNED_IN_FIRST),
        "POST /api/v1/workspaces": ok<CreateRefusal>({ error: "Imbue Cloud is at capacity right now" }, 503),
      },
      afterStart: clicking("#start-sign-in"),
    }),
    firstRunScenario("firstrun-without-account", "Use without an account", {
      note: "The create form in a modal, on its this-computer preset.",
      answers: formDefaults(SIGNED_OUT),
      afterStart: clicking("#start-without-account"),
    }),
    {
      id: "firstrun-consent",
      group: "First run",
      label: "Error-reporting consent",
      route: "/consent",
      seed: FIRST_RUN_SEED,
    },
    {
      id: "firstrun-create-accepted",
      group: "First run",
      label: "Accepted, on to the creating page",
      route: "/start",
      seed: FIRST_RUN_SEED,
      snapshot: () => withAttemptRow("creating")(baseSnapshot([])),
      answers: {
        ...signInAnswers(SIGNED_IN_FIRST),
        "POST /api/v1/workspaces": ok<CreateAccepted>({ operation_id: ATTEMPT_ID }, 202),
        ...creatingAnswers(liveDetail(true), {
          status: "CLONING_REPO",
          progress: progress(12, "Getting the template", "", false),
        }),
      },
      streams: CREATE_LOG_LINES,
      afterStart: clicking("#start-sign-in"),
    },

    // The AI-key dialog.
    aiKeysScenario("create-ai-keys", "Ready"),
    aiKeysScenario("create-ai-keys-loading", "Loading", { answers: { "GET /ui/api/ai-keys": "pending" } }),
    aiKeysScenario("create-ai-keys-load-failed", "Failed to load", {
      answers: { "GET /ui/api/ai-keys": ok({ error: "Internal error" }, 500) },
    }),
    aiKeysScenario("create-ai-keys-no-account", "No owning account", {
      answers: {
        "GET /ui/api/ai-keys": ok<AiKeysContext>({
          ...AI_KEYS_CONTEXT,
          account_id: "",
          account_email: "",
          error_message:
            "This workspace has no associated Imbue account. Associate one on the workspace's settings page first.",
        }),
      },
    }),
    aiKeysScenario("create-ai-keys-minted", "Key created", {
      answers: { "POST /ui/api/passthrough/connector/*/keys/workspace-mint": ok(MINTED_KEY) },
      afterStart: clickingButton("Create key"),
    }),
    aiKeysScenario("create-ai-keys-mint-failed", "Key creation failed", {
      answers: { "POST /ui/api/passthrough/connector/*/keys/workspace-mint": ok({ detail: "Internal error" }, 500) },
      afterStart: clickingButton("Create key"),
    }),
  ],
};
