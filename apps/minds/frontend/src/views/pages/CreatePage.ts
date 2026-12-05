// The create form (port of Create.jinja + its inline script): the
// where-to-run preset cards backed by an advanced view whose selects are
// always the source of truth on submit. Submission POSTs the existing
// /api/v1/workspaces front door and routes to /creating/<operation_id>. DOM
// ids match the legacy form (the e2e workspace runner drives them).
//
// The same component also runs embedded in a modal (the sign-in page's "Use
// without an account", the creation page's Retry): there the masthead is the
// modal's, the caller picks the opening preset, and a successful submit
// reports the operation id instead of routing.
//
// A create that raises the question of setting a master password (a
// workspace that is not on Imbue Cloud, with backups, under an account that
// has none) asks it in a dialog first, and goes out once it is answered.

import m from "mithril";
import { getAppContext } from "../../app-context";
import type { CreateFormDefaults, LocalBackendPrerequisite } from "../../models/create";
import type { MachineSizeDimension } from "../../models/machineSize";
import {
  backupProviderLabel,
  connectionBackendOptionFor,
  fetchCreateFormDefaults,
  submitCreateRequest,
} from "../../models/create";
import { TextResponseBody } from "../../models/errors";
import { shortRepository } from "../../models/createFailureCopy";
import type { ErrorAction } from "../../models/errors";
import { BackupsQuestionModel, OWN_STORAGE_HELD_ON_CREATE_SENTENCE } from "../../models/masterPassword";
import type { ConnectionOwnerOption } from "../../models/providers";
import { LOCAL_PROFILE_USER_ID } from "../../models/providers";
import { computerFor } from "../../platform/adapter";
import { getPlatform } from "../../platform/current";
import { BackupsQuestionDialog } from "../components/BackupsQuestionDialog";
import { Button, ButtonSubmit } from "../components/Button";
import { FormLabel, Select, TextInput, Textarea } from "../components/FormControls";
import { Link } from "../components/Link";
import { PageNarrowContainer } from "../components/Layout";
import { MachineSizeInput } from "../components/MachineSizeInput";
import { DialogCloseButton, Modal, type ModalBackdrop } from "../components/Modal";
import { ErrorNotice, restartAppActions } from "../components/ErrorDisplay";
import { InlineError } from "../components/errorDesign";
import { variantBesideErrors } from "../components/variantBesideErrors";
import { CloudAccountsModal, CloudAccountsModalState } from "./create/CloudAccountsModal";
import { slowStartNotice } from "./create/ComputeNotices";
import { PresetCards } from "./create/PresetCards";
import { PrerequisiteNotice } from "./create/PrerequisiteNotice";
import type { PresetName } from "./create/form-model";
import {
  CREATE_NO_RESPONSE,
  isSubmitErrorClearedByRestart,
  isSubmitErrorClearedBySignIn,
  CreateFormModel,
  SIGNED_IN_ACCOUNT_NOT_READY,
  createSubmitRefusal,
  isMasterPasswordRequiredRefusal,
  presetOpensAdvanced,
  regionChoiceLabel,
} from "./create/form-model";
import { ImbueCloudSignInGate } from "./create/sign-in-gate";
import { renderSwitch, renderSwitchWord } from "../components/Switch";
import { ENABLE_SHARING_LABEL, SHARING_SENTENCE } from "./workspace/ShareTab";

export interface CreatePageAttrs {
  /** `page` (the default) is the routed /create page; `embedded` is the form inside a modal. */
  mode?: "page" | "embedded";
  /** The preset to open on; the page defaults to remote. With `retryId`, applied over the attempt's settings. */
  initialPreset?: PresetName;
  /** Prefill from an interrupted / failed attempt's record (the page reads `?retry=` instead). */
  retryId?: string;
  /** The window's account can't use Imbue Cloud (e.g. the waitlist, a suspended account): Imbue backups and sharing open off. */
  isImbueCloudRefused?: boolean;
  /** Embedded mode's outcome: called with the new attempt's operation id instead of routing. */
  onSubmitted?: (operationId: string) => void;
}

export const USE_DOORWAY_LABEL = "Run this workspace's machine on the doorway (experimental)";

/**
 * The create form in a modal, as the sign-in page's "Use without an account"
 * and the creation page's Retry host it: one shell (size, title) around the embedded
 * form, so the two hosts cannot drift. `key` and `id` are the caller's, since
 * both render it inside a keyed fragment and name it for tests.
 */
export function createFormModal(
  attrs: Omit<CreatePageAttrs, "mode"> & {
    key: string;
    id: string;
    onClose: () => void;
    backdrop?: ModalBackdrop;
  },
): m.Children {
  const { key, id, onClose, backdrop, ...form } = attrs;
  return m(
    Modal,
    { key, id, isOpen: true, size: "xl", onClose, cardExtra: "relative", backdrop },
    [
      m(DialogCloseButton, { onClose }),
      m("h2", { class: "type-heading mb-4 pr-8" }, "Create a workspace"),
      m(CreatePage, { mode: "embedded", ...form }),
    ],
  );
}

/** The compute select's value for the row that opens the add-connection modal for a backend. */
const ADD_CONNECTION_PREFIX = "ADD:";

/** The article a backend label takes in "add a ... connection"; the served labels (AWS, Azure, GCP, Modal) all start with a letter. */
function indefiniteArticle(label: string): string {
  return /^[aeiou]/i.test(label) ? "an" : "a";
}

const LINK_BUTTON_EXTRA =
  "!p-0 !bg-transparent !type-helper !text-tertiary hover:!bg-transparent hover:!text-primary hover:underline " +
  "whitespace-nowrap";

export const CreatePage: m.ClosureComponent<CreatePageAttrs> = (initialVnode) => {
  const attrs = initialVnode.attrs;
  const isEmbedded = attrs.mode === "embedded";
  const model = new CreateFormModel();
  const connectionModal = new CloudAccountsModalState();
  // Set once the form is gone, so a create a sign-in enabled does not go out from it.
  let isRemoved = false;
  // Imbue Cloud asked for in a window with no signed-in account: the gate
  // supplies one, reloads the form under it, and the create goes out on its own.
  const signInGate = new ImbueCloudSignInGate({
    model,
    isRemoved: () => isRemoved,
    create: () => createNow(true),
    setSubmitError: (message) => {
      model.submitError = message;
      model.submitErrorField = "";
    },
  });
  const backupsQuestion = new BackupsQuestionModel();
  let hostNameDebounce: ReturnType<typeof setTimeout> | null = null;
  let availabilitySequence = 0;

  // Re-probe the machine after the user installed something: only the
  // prerequisite facts move, every edit in the form stays. A failed re-probe
  // leaves the notice as it was, which is still what the machine last said.
  // The local preset's compute mode can move with the facts, and the host-name
  // verdict is keyed on the mode, so it is re-checked like any other mode change.
  function checkPrerequisitesAgain(): void {
    fetchCreateFormDefaults(null, getAppContext().shell.accountId)
      .then((defaults) => {
        model.refreshPrerequisites(defaults);
        scheduleHostNameValidation();
        m.redraw();
      })
      .catch((error: unknown) => {
        console.error("Could not re-check the local prerequisites", error);
      });
  }

  /** The notice for one local backend's unmet prerequisite, or nothing. */
  function prerequisiteNotice(prerequisite: LocalBackendPrerequisite | null, id: string): m.Children {
    if (prerequisite === null) return null;
    return m(PrerequisiteNotice, { prerequisite, onCheckAgain: checkPrerequisitesAgain, id });
  }

  function selectPreset(name: PresetName): void {
    model.applyPreset(name);
    if (presetOpensAdvanced(name)) model.isAdvancedOpen = true;
    scheduleHostNameValidation();
  }

  /** Whether this window is the device's: its form offers no Imbue Cloud card, its workspaces being the device's own. */
  function isDeviceWindow(): boolean {
    return getAppContext().shell.accountId === LOCAL_PROFILE_USER_ID;
  }

  function scheduleHostNameValidation(): void {
    if (hostNameDebounce !== null) clearTimeout(hostNameDebounce);
    hostNameDebounce = setTimeout(() => {
      model.validateHostNameLive();
      const trimmed = model.hostName.trim();
      if (trimmed === "" || model.hostNameState === "invalid") {
        m.redraw();
        return;
      }
      // Whether a name is taken is asked of the user's own providers; where
      // there are none, the format is all there is to check.
      const computer = computerFor(getPlatform(), "hasLocalProviders");
      if (computer === null) {
        m.redraw();
        return;
      }
      const key = model.hostNameAvailabilityKey();
      const sequence = ++availabilitySequence;
      computer.hostNames
        .availability(model.hostNameAvailabilityQuery())
        .then((result) => {
          // Only a JSON answer to a check that succeeded is a verdict.
          const data =
            result.ok && !(result.body instanceof TextResponseBody)
              ? (result.body as { available?: boolean } | null)
              : null;
          if (sequence !== availabilitySequence || data === null) return;
          model.applyAvailabilityVerdict(key, data.available !== false);
          m.redraw();
        })
        .catch(() => undefined);
    }, 300);
  }

  function submit(event: SubmitEvent): void {
    event.preventDefault();
    // A create is already on its way.
    if (model.isSubmitting) return;
    createNow(false);
  }

  /** `isAfterSignIn`: a create a sign-in just enabled, which must not ask for another. */
  function createNow(isAfterSignIn: boolean): void {
    // The button is held while a prerequisite is unmet; a submit that still
    // arrives (Enter in a field) is refused the same way.
    if (model.unmetPrerequisiteForSubmit() !== null) return;
    if (!model.validateHostNameFormatForSubmit()) {
      model.isAdvancedOpen = true;
      return;
    }
    // A size that is not a whole number is refused here, where the field can
    // say so, rather than by the server as a bare 422.
    if (model.invalidMachineSizeDimensions().length > 0) {
      model.isAdvancedOpen = true;
      return;
    }
    if (model.imbueCloudNeedsAccount()) {
      if (isAfterSignIn) {
        model.submitError = SIGNED_IN_ACCOUNT_NOT_READY;
        model.submitErrorField = "";
      } else {
        signInGate.start();
      }
      return;
    }
    // The choice is held in the form; a compute picked after it is refused here, as the backend refuses it.
    if (model.backupProvider === "API_KEY" && model.isOwnStorageHeldForMasterPassword()) {
      model.submitError = OWN_STORAGE_HELD_ON_CREATE_SENTENCE;
      model.submitErrorField = "backup_provider";
      model.isAdvancedOpen = true;
      return;
    }
    if (model.isMasterPasswordQuestionRaised()) {
      askAboutBackups(isAfterSignIn);
      return;
    }
    model.isSubmitting = true;
    model.submitError = "";
    model.submitErrorField = "";
    postCreate(isAfterSignIn);
  }

  /** Ask whether to set a master password, and send the create once the account has answered. */
  function askAboutBackups(isAfterSignIn: boolean): void {
    backupsQuestion.ask(
      model.accountId,
      (answer) => {
        model.noteMasterPasswordAnswer(answer);
        if (!isRemoved) createNow(isAfterSignIn);
      },
      () => model.noteMasterPasswordAnswer("SET"),
    );
  }

  function postCreate(isAfterSignIn: boolean): void {
    void submitCreateRequest({ ...model.submitBody() }).then((result) => {
      if (result.status === 0) {
        model.isSubmitting = false;
        model.submitError = CREATE_NO_RESPONSE;
        m.redraw();
        return;
      }
      if (result.status === 202 && typeof result.data.operation_id === "string") {
        if (attrs.onSubmitted) {
          attrs.onSubmitted(result.data.operation_id);
        } else {
          m.route.set(`/creating/${result.data.operation_id}`);
        }
        return;
      }
      if (isMasterPasswordRequiredRefusal(result)) {
        // The account's answer moved since the form read it.
        model.isSubmitting = false;
        model.noteMasterPasswordUnanswered();
        askAboutBackups(isAfterSignIn);
        m.redraw();
        return;
      }
      const error = createSubmitRefusal(result);
      if (error.redirectUrl && !isAfterSignIn) {
        // The server's no-account backstop: sign in, as the form would have.
        model.isSubmitting = false;
        signInGate.start();
        m.redraw();
        return;
      }
      model.isSubmitting = false;
      // The no-account backstop answering the create a sign-in just enabled.
      model.submitError = error.redirectUrl ? SIGNED_IN_ACCOUNT_NOT_READY : error.message;
      model.submitErrorField = error.field;
      if (error.field) model.isAdvancedOpen = true;
      m.redraw();
    });
  }

  function fieldRing(fieldId: string): string {
    return model.submitErrorField === fieldId ? " !ring-1 ring-important" : "";
  }

  /** Whether the refusal names a field the form is drawing, so it goes under that field instead of at the top. */
  function isSubmitErrorUnderField(): boolean {
    switch (model.submitErrorField) {
      case "git_url":
        return true;
      case "host_name":
        // The name's own live check, when it has something to say, holds that spot.
        return !model.hostNameError;
      case "backup_api_key_env":
        return model.backupProvider === "API_KEY";
      case "use_doorway":
        return model.isDoorwayOffered();
      default:
        return false;
    }
  }

  /** The buttons of the refusal drawn at the top; empty when none is drawn there. */
  function topSubmitErrorActions(): ErrorAction[] {
    if (!model.submitError || isSubmitErrorUnderField()) return [];
    if (isSubmitErrorClearedBySignIn(model.submitErrorField)) {
      return [{ label: "Sign in", onclick: () => signInGate.start() }];
    }
    return isSubmitErrorClearedByRestart(model.submitError) ? restartAppActions() : [];
  }

  /** The server's refusal under the field it names, when isSubmitErrorUnderField. */
  function fieldError(fieldId: string): m.Children {
    if (!model.submitError || model.submitErrorField !== fieldId || !isSubmitErrorUnderField()) return null;
    return m(
      "div",
      { id: `${fieldId}-error`, role: "alert", class: "mt-1" },
      m(InlineError, { message: model.submitError }),
    );
  }

  /** The CPUs / memory / disk fields for a mode sized by numbers (DOCKER, LIMA, MODAL), the disk alone for a cloud
   * (AWS, GCP, AZURE, whose CPUs and memory come from the instance type above); nothing for the others. */
  function machineSizeRow(): m.Children {
    const defaults = model.machineSizeDefaults();
    const draft = model.machineSizeDraft();
    if (defaults === null || draft === null) return null;
    const invalid = new Set(model.invalidMachineSizeDimensions());
    const machineSizeField = (dimension: MachineSizeDimension, label: string): m.Children =>
      m(MachineSizeInput, {
        dimension,
        label,
        value: draft[dimension],
        isInvalid: invalid.has(dimension),
        oninput: (text: string) => model.setMachineSizeField(dimension, text),
      });
    const isDiskOnly = defaults.cpu_count === null && defaults.memory_gb === null;
    return m("div", { id: "machine-size-row" }, [
      m("div", { class: "flex items-start justify-between gap-3" }, [
        m("div", [
          m(
            FormLabel,
            { target: isDiskOnly ? "machine-size-disk_gb" : "machine-size-cpu_count", inline: true },
            isDiskOnly ? "Disk size" : "Machine size",
          ),
          m(
            "p",
            { class: "mt-1 type-helper text-tertiary" },
            isDiskOnly
              ? "The machine's disk, in GB. Its data lives on what is left after the system's own 20 GB. Whole number."
              : defaults.disk_gb === null
                ? "CPUs and memory the machine is capped at. Whole numbers."
                : "CPUs and memory the machine boots with, and the disk its data lives on. Whole numbers.",
          ),
        ]),
        m("div", { class: "flex flex-wrap items-center justify-end gap-3" }, [
          defaults.cpu_count === null ? null : machineSizeField("cpu_count", "CPUs"),
          defaults.memory_gb === null ? null : machineSizeField("memory_gb", "GB RAM"),
          defaults.disk_gb === null ? null : machineSizeField("disk_gb", "GB disk"),
        ]),
      ]),
      invalid.size > 0
        ? m(
            "div",
            { id: "machine-size-error", class: "mt-1", role: "alert" },
            m(InlineError, {
              message: "Each size must be a whole number of at least 1.",
            }),
          )
        : null,
    ]);
  }

  function advancedView(defaults: CreateFormDefaults, ownerOptions: readonly ConnectionOwnerOption[]): m.Children {
    const regionOptions = model.regionOptions();
    const instanceTypeOptions = model.instanceTypeOptions();
    const pinnedRegion = model.pinnedRegion();
    const capabilities = getPlatform().capabilities;
    return m(
      "div",
      {
        id: "advanced-view",
        class: model.isAdvancedOpen ? "mt-8" : "hidden mt-8",
      },
      [
        m("div", { class: "mx-auto max-w-[560px] flex flex-col gap-4" }, [
          m("div", [
            m(FormLabel, { target: "host_name" }, "Name"),
            m(
              "p",
              { class: "mb-1 type-helper text-tertiary" },
              "Leave empty to name it automatically",
            ),
            m(TextInput, {
              id: "host_name",
              name: "host_name",
              placeholder: "my-workspace",
              value: model.hostName,
              extra: model.hostNameError
                ? "!border-important focus:!outline-important"
                : "",
              oninput: (event: InputEvent) => {
                model.hostName = (event.target as HTMLInputElement).value;
                scheduleHostNameValidation();
              },
            }),
            model.hostNameError
              ? m(
                  "div",
                  { id: "host-name-error", class: "mt-1" },
                  m(InlineError, { message: model.hostNameError }),
                )
              : m("p", { id: "host-name-error", class: "hidden" }),
            fieldError("host_name"),
          ]),
          !capabilities.hasLocalProviders ? null : m("div", [
            m("div", { class: "flex items-start justify-between gap-3" }, [
              m("div", [
                m(
                  FormLabel,
                  { target: "launch_mode", inline: true },
                  "Compute provider",
                ),
                model.launchSelection().mode === "MODAL"
                  ? m(
                      "p",
                      {
                        id: "modal-direct-note",
                        class: "mt-1 type-helper text-tertiary",
                      },
                      ["Modal sandboxes stop after about a day."],
                    )
                  : null,
              ]),
              m(
                Select,
                {
                  id: "launch_mode",
                  name: "launch_mode",
                  width: "w-48",
                  extra: fieldRing("launch_mode"),
                  value: model.launchValue,
                  onchange: (event: Event) => {
                    const value = (event.target as HTMLSelectElement).value;
                    if (value.startsWith(ADD_CONNECTION_PREFIX)) {
                      const backend = connectionBackendOptionFor(
                        defaults.connection_backends,
                        value.slice(ADD_CONNECTION_PREFIX.length),
                      );
                      if (backend !== null) {
                        connectionModal.openForBackend(
                          backend,
                          {
                            userId: model.selectedOwnerUserId(),
                            label: model.selectedAccountEmail(),
                          },
                          defaults.region_selected_by_launch_mode,
                          ownerOptions,
                        );
                      }
                      // Revert the select to the previous real selection.
                      (event.target as HTMLSelectElement).value =
                        model.launchValue;
                      return;
                    }
                    model.launchValue = value;
                    model.selectedPreset = null;
                    scheduleHostNameValidation();
                  },
                },
                [
                  model.launchOptions().map((option) =>
                    m(
                      "option",
                      {
                        value: option.value,
                        selected: model.launchValue === option.value,
                        disabled: option.isDisabled,
                      },
                      option.label,
                    ),
                  ),
                  defaults.connection_backends.map((backend) =>
                    m(
                      "option",
                      { value: `${ADD_CONNECTION_PREFIX}${backend.name}` },
                      `add ${indefiniteArticle(backend.label)} ${backend.label} connection…`,
                    ),
                  ),
                ],
              ),
            ]),
            model.accountId === "" && model.launchValue === "IMBUE_CLOUD"
              ? m(
                  "p",
                  {
                    id: "launch-mode-account-error",
                    class: "mt-1 type-helper text-warning text-right",
                  },
                  "Imbue Cloud needs a signed-in account; Create will ask you to sign in.",
                )
              : null,
            model.isSelectedAccountLocked()
              ? m(
                  "p",
                  {
                    id: "launch-mode-locked-note",
                    class: "mt-1 type-helper text-warning",
                  },
                  "Locked: enter your master password to use this account's connections",
                )
              : null,
            pinnedRegion !== ""
              ? m(
                  "p",
                  {
                    id: "connection-region-note",
                    class: "mt-1 type-helper text-tertiary",
                  },
                  `Runs in ${pinnedRegion} — fixed when this connection was added. For a different region, add ` +
                    "another connection with the same keys.",
                )
              : null,
            // The compute mode's own requirement (Docker's daemon, Lima's QEMU and
            // KVM); the runtime's (runsc) is annotated under the runtime selector.
            prerequisiteNotice(
              model.unmetPrerequisiteForLaunchMode(),
              "launch-mode-prerequisite",
            ),
          ]),
          !capabilities.hasBackupDestinationChoice ? null : m("div", [
            m("div", { class: "flex items-center justify-between gap-3" }, [
              m(
                FormLabel,
                { target: "backup_provider", inline: true },
                "Backup provider",
              ),
              m(
                Select,
                {
                  id: "backup_provider",
                  name: "backup_provider",
                  width: "w-48",
                  extra: fieldRing("backup_provider"),
                  value: model.backupProvider,
                  onchange: (event: Event) => {
                    model.setBackupProvider(
                      (event.target as HTMLSelectElement).value,
                    );
                    model.selectedPreset = null;
                  },
                },
                defaults.backup_providers.map((provider) =>
                  m(
                    "option",
                    {
                      value: provider,
                      selected: model.backupProvider === provider,
                      disabled:
                        (provider === "IMBUE_CLOUD" && model.accountId === "") ||
                        (provider === "API_KEY" && model.isOwnStorageHeldForMasterPassword()),
                    },
                    backupProviderLabel(provider),
                  ),
                ),
              ),
            ]),
            model.accountId === "" && model.backupProvider === "IMBUE_CLOUD"
              ? m(
                  "p",
                  {
                    id: "backup-provider-account-error",
                    class: "mt-1 type-helper text-warning text-right",
                  },
                  "Backups to Imbue Cloud need a signed-in account; Create will ask you to sign in.",
                )
              : null,
            model.isOwnStorageHeldForMasterPassword()
              ? m(
                  "p",
                  {
                    id: "backup-provider-master-password-needed",
                    class: "mt-1 type-helper text-tertiary text-right",
                  },
                  OWN_STORAGE_HELD_ON_CREATE_SENTENCE,
                )
              : null,
            model.backupProvider === "API_KEY"
              ? m("div", { id: "backup-api-key-row", class: "mt-2" }, [
                  m(
                    FormLabel,
                    { target: "backup_api_key_env" },
                    "restic environment",
                  ),
                  m("p", { class: "mb-1 type-helper text-tertiary" }, [
                    "Written verbatim to restic.env. Don't set RESTIC_PASSWORD -- Imbue Studio assigns each workspace its ",
                    "own. See the ",
                    m(
                      Link,
                      {
                        href: "https://restic.readthedocs.io/en/stable/040_backup.html#environment-variables",
                        target: "_blank",
                        rel: "noopener",
                      },
                      "restic docs",
                    ),
                    ".",
                  ]),
                  m(Textarea, {
                    id: "backup_api_key_env",
                    name: "backup_api_key_env",
                    rows: 6,
                    extra: "font-mono" + fieldRing("backup_api_key_env"),
                    value: model.backupApiKeyEnv,
                    oninput: (event: InputEvent) => {
                      model.backupApiKeyEnv = (
                        event.target as HTMLTextAreaElement
                      ).value;
                    },
                  }),
                  fieldError("backup_api_key_env"),
                ])
              : null,
          ]),
          !capabilities.hasPublishing ? null : m("div", { id: "web-access-row" }, [
            m("div", { class: "flex items-center justify-between gap-3" }, [
              m(
                FormLabel,
                { target: "enable_web_access", inline: true },
                ENABLE_SHARING_LABEL,
              ),
              m("span", { class: "flex shrink-0 items-center gap-2" }, [
                renderSwitch({
                  id: "enable_web_access",
                  isOn: model.enableWebAccess,
                  label: ENABLE_SHARING_LABEL,
                  onFlip: (isOn) => {
                    model.setWebAccess(isOn);
                  },
                }),
                renderSwitchWord({
                  id: "web-access-word",
                  isOn: model.enableWebAccess,
                }),
              ]),
            ]),
            m(
              "p",
              { class: "mt-1 type-helper text-tertiary" },
              SHARING_SENTENCE,
            ),
            model.enableWebAccess && model.accountId === ""
              ? m(
                  "p",
                  {
                    id: "web-access-account-error",
                    class: "mt-1 type-helper text-warning",
                  },
                  "Sharing needs a signed-in account, so turn it off to create this workspace.",
                )
              : null,
          ]),
          regionOptions.length > 0
            ? m("div", { id: "region-row" }, [
                m("div", { class: "flex items-start justify-between gap-3" }, [
                  m("div", [
                    m(FormLabel, { target: "region", inline: true }, "Region"),
                    m(
                      "p",
                      { class: "mt-1 type-helper text-tertiary" },
                      model.launchSelection().mode === "MODAL"
                        ? "Any lets Modal place the sandbox wherever it has room, which is cheapest; pinning a region costs more."
                        : "Where the machine is created. If a region is out of capacity, try another.",
                    ),
                  ]),
                  m(
                    Select,
                    {
                      id: "region",
                      name: "region",
                      width: "w-48",
                      extra: fieldRing("region"),
                      value: model.selectedRegion(),
                      onchange: (event: Event) => {
                        model.setRegion(
                          (event.target as HTMLSelectElement).value,
                        );
                        scheduleHostNameValidation();
                      },
                    },
                    regionOptions.map((region) =>
                      m(
                        "option",
                        {
                          value: region,
                          selected: region === model.selectedRegion(),
                        },
                        regionChoiceLabel(region),
                      ),
                    ),
                  ),
                ]),
              ])
            : null,
          instanceTypeOptions.length > 0
            ? m("div", { id: "instance-type-row" }, [
                m("div", { class: "flex items-start justify-between gap-3" }, [
                  m("div", [
                    m(
                      FormLabel,
                      { target: "instance_type", inline: true },
                      "Machine size",
                    ),
                    m(
                      "p",
                      { class: "mt-1 type-helper text-tertiary" },
                      "Billed to your account while the machine runs. 8 GB is the tested default.",
                    ),
                  ]),
                  m(
                    Select,
                    {
                      id: "instance_type",
                      name: "instance_type",
                      width: "w-80",
                      value: model.selectedInstanceType(),
                      onchange: (event: Event) => {
                        model.setInstanceType(
                          (event.target as HTMLSelectElement).value,
                        );
                      },
                    },
                    instanceTypeOptions.map(([value, label]) =>
                      m(
                        "option",
                        {
                          value,
                          selected: value === model.selectedInstanceType(),
                        },
                        label,
                      ),
                    ),
                  ),
                ]),
              ])
            : null,
          machineSizeRow(),
          model.isRuntimeShown()
            ? m("div", { id: "runtime-row" }, [
                m("div", { class: "flex items-center justify-between gap-3" }, [
                  m(
                    FormLabel,
                    { target: "runtime", inline: true },
                    "Container runtime",
                  ),
                  m(
                    Select,
                    {
                      id: "runtime",
                      name: "runtime",
                      width: "w-48",
                      value: model.runtime,
                      onchange: (event: Event) => {
                        model.runtime = (
                          event.target as HTMLSelectElement
                        ).value;
                      },
                    },
                    defaults.docker_runtimes.map((runtime) =>
                      m(
                        "option",
                        { value: runtime, selected: runtime === model.runtime },
                        runtime.toLowerCase(),
                      ),
                    ),
                  ),
                ]),
                prerequisiteNotice(
                  model.unmetPrerequisiteForRuntime(),
                  "runtime-prerequisite",
                ),
              ])
            : null,
          model.isDoorwayOffered()
            ? m("div", { id: "use-doorway-row" }, [
                m("div", { class: "flex items-center justify-between gap-3" }, [
                  m(
                    FormLabel,
                    { target: "use_doorway", inline: true },
                    USE_DOORWAY_LABEL,
                  ),
                  m("span", { class: "flex shrink-0 items-center gap-2" }, [
                    renderSwitch({
                      id: "use_doorway",
                      isOn: model.useDoorway,
                      label: USE_DOORWAY_LABEL,
                      onFlip: (isOn) => {
                        model.useDoorway = isOn;
                      },
                    }),
                    renderSwitchWord({
                      id: "use-doorway-word",
                      isOn: model.useDoorway,
                    }),
                  ]),
                ]),
                fieldError("use_doorway"),
              ])
            : null,
          // Which template a workspace is made from is the release channel's
          // where a create names none, and the form then offers neither field.
          !capabilities.hasTemplateChoice ? null : [
          m("hr", { class: "border-t border-dashed border-default my-2" }),
          m("div", [
            m(FormLabel, { target: "git_url" }, "Repository"),
            m(
              "p",
              { class: "mb-1 type-helper text-tertiary" },
              "Git URL or local path",
            ),
            m(TextInput, {
              id: "git_url",
              name: "git_url",
              placeholder: "https://github.com/user/repo.git",
              required: true,
              extra: fieldRing("git_url"),
              value: model.gitUrl,
              oninput: (event: InputEvent) => {
                model.gitUrl = (event.target as HTMLInputElement).value;
              },
            }),
            fieldError("git_url"),
          ]),
          m("div", [
            m(FormLabel, { target: "branch" }, "Branch"),
            m(
              "p",
              { class: "mb-1 type-helper text-tertiary" },
              "Defaults to the template version this app was released with",
            ),
            m(TextInput, {
              id: "branch",
              name: "branch",
              placeholder: "this app's version",
              value: model.branch,
              oninput: (event: InputEvent) => {
                model.branch = (event.target as HTMLInputElement).value;
              },
            }),
          ]),
          ],
        ]),
      ],
    );
  }

  return {
    oninit() {
      const retryId = attrs.retryId ?? m.route.param("retry") ?? null;
      fetchCreateFormDefaults(retryId, getAppContext().shell.accountId)
        .then((defaults) => {
          model.applyDefaults(defaults);
          // An embedded caller's opening preset; over a retry's prefill it
          // sets only where the workspace runs.
          if (attrs.initialPreset !== undefined) selectPreset(attrs.initialPreset);
          if (attrs.isImbueCloudRefused === true) model.turnOffImbueCloudServices();
          // The device's window offers no Imbue Cloud card, so the form
          // cannot open on the selection it does not show.
          if (isDeviceWindow() && model.selectedPreset === "remote") {
            selectPreset("local");
          }
          m.redraw();
        })
        .catch(() => {
          model.loadError = "Could not load the create form. Please try again.";
          m.redraw();
        });
      // Deep-links that pre-fill a repo/branch open the advanced view.
      const gitUrl = m.route.param("git_url");
      const branch = m.route.param("branch");
      if (gitUrl) model.gitUrl = gitUrl;
      if (branch) model.branch = branch;
      if (gitUrl || branch) {
        model.isAdvancedOpen = true;
        model.selectedPreset = null;
      }
    },
    onupdate() {
      signInGate.sync();
    },
    onremove() {
      isRemoved = true;
      if (hostNameDebounce !== null) clearTimeout(hostNameDebounce);
    },
    view() {
      const defaults = model.defaults;
      const capabilities = getPlatform().capabilities;
      const ownerOptions = getAppContext().stores.providers.connectionOwnerOptions();
      // Embedded, the modal is the page: no centering container, and the
      // masthead is the modal's own title.
      const container = (content: m.Children): m.Children =>
        isEmbedded ? m("div", { class: "w-full" }, content) : m(PageNarrowContainer, { padding: "form", maxWidth: "max-w-[720px]" }, content);
      return container([
        // Beside the form and not in it: the dialog is a form of its own.
        m(BackupsQuestionDialog, { model: backupsQuestion }),
        defaults === null
          ? m("p", { class: "type-helper text-tertiary text-center " + (isEmbedded ? "py-12" : "pt-24") }, model.loadError || "Loading…")
          : m(
              "form",
              {
                id: "create-form",
                onsubmit: submit,
                // Native validation cannot surface a bubble on a control the
                // simple view keeps hidden (Chrome blocks the submit with a
                // console-only "not focusable" error), so reveal the advanced
                // view whenever a control in it is flagged invalid.
                oncreate: (vnode: { dom: Element }) => {
                  vnode.dom.addEventListener(
                    "invalid",
                    () => {
                      if (!model.isAdvancedOpen) {
                        model.isAdvancedOpen = true;
                        m.redraw();
                      }
                    },
                    true,
                  );
                },
              },
              [
                isEmbedded
                  ? null
                  : m(
                      "div",
                      { class: "text-center mb-12" },
                      // The question is the provider choice's: with one place to run, the page is named for what it does.
                      capabilities.hasLocalProviders
                        ? [
                            m("p", { class: "type-label uppercase tracking-wide text-secondary" }, "Create a workspace"),
                            m("h1", { class: "type-heading-lg text-primary mt-1" }, "Where should it run?"),
                          ]
                        : m("h1", { class: "type-heading-lg text-primary" }, "Create a workspace"),
                    ),
                model.retryUnavailableReason
                  ? m(ErrorNotice, {
                      id: "retry-unavailable",
                      error: { message: model.retryUnavailableReason, details: "" },
                      isBugReportOffered: false,
                      extra: "mb-6",
                    })
                  : null,
                model.submitError && !isSubmitErrorUnderField()
                  ? m(
                      "div",
                      { id: "create-error", class: "mb-6" },
                      m(ErrorNotice, {
                        id: "create-submit-error",
                        error: { message: model.submitError, details: "" },
                        actions: topSubmitErrorActions(),
                      }),
                    )
                  : m("p", { id: "create-error", class: "hidden" }),
                m("div", { id: "simple-view", class: model.isAdvancedOpen ? "hidden" : "" }, [
                  // The radio group owns only the cards: the notice below it
                  // carries its own controls, which are not part of the choice.
                  capabilities.hasLocalProviders
                    ? m(
                        "div",
                        { role: "radiogroup", "aria-label": "Where to run your workspace" },
                        m(PresetCards, {
                          selectedPreset: model.selectedPreset,
                          isRemoteOffered: !isDeviceWindow(),
                          onSelect: selectPreset,
                        }),
                      )
                    : null,
                  // The local card stays selectable: the notice says what to
                  // install so the machine can run it, and "Check again"
                  // re-probes without leaving the page. It covers whatever
                  // holds Create, so a selection made in Advanced (a compute
                  // mode, the runsc runtime) is still explained here after
                  // "Back to simple configuration", where its own notice is
                  // hidden with the panel.
                  prerequisiteNotice(model.unmetPrerequisiteForSubmit(), "submit-prerequisite"),
                ]),
                m(
                  "div",
                  {
                    class: "flex items-center justify-between mt-8 type-helper",
                  },
                  [
                    // The workspace belongs to the window's account; the titlebar's switcher is where that changes.
                    m(
                      "span",
                      {
                        id: "create-account",
                        class:
                          "type-helper text-tertiary truncate max-w-[260px]",
                      },
                      model.selectedAccountEmail() ||
                        (capabilities.hasDeviceAccount ? "Local account (this device only)" : ""),
                    ),
                    !model.isAdvancedOpen
                      ? m(
                          "span",
                          { id: "advanced-toggle-wrap" },
                          m(
                            Button,
                            {
                              variant: "ghost",
                              id: "toggle-advanced",
                              extra: LINK_BUTTON_EXTRA,
                              onclick: () => {
                                model.isAdvancedOpen = true;
                              },
                            },
                            "Advanced Configuration",
                          ),
                        )
                      : m(
                          "span",
                          { id: "simple-toggle-wrap" },
                          m(
                            Button,
                            {
                              variant: "ghost",
                              id: "back-to-simple",
                              extra: LINK_BUTTON_EXTRA,
                              onclick: () => {
                                model.isAdvancedOpen = false;
                              },
                            },
                            "Back to simple configuration",
                          ),
                        ),
                  ],
                ),
                advancedView(defaults, ownerOptions),
                slowStartNotice("slow-start-notice", model.isSlowStartCompute()),
                // A retry of a create made from an App link installs that app again; the form has no field for it.
                model.appGitUrl !== ""
                  ? m(
                      "p",
                      { id: "create-app-note", class: "mt-6 text-center type-helper text-tertiary" },
                      `The app ${shortRepository(model.appGitUrl)} is installed once the workspace is ready.`,
                    )
                  : null,
                m(
                  "div",
                  { class: "flex justify-center mt-16" },
                  m(
                    ButtonSubmit,
                    {
                      id: "create-submit",
                      variant: variantBesideErrors(
                        "primary",
                        model.submitError && !isSubmitErrorUnderField()
                          ? [{ message: model.submitError, actions: topSubmitErrorActions() }]
                          : [],
                      ),
                      extra: "w-80",
                      disabled: model.isSubmitting || model.unmetPrerequisiteForSubmit() !== null,
                    },
                    model.isSubmitting ? "Creating..." : "Create",
                  ),
                ),
                capabilities.hasLocalProviders
                  ? m(CloudAccountsModal, {
                      state: connectionModal,
                      regionOptionsByBackend: defaults.region_options_by_launch_mode,
                      backends: defaults.connection_backends,
                      ownerOptions,
                      onAccountAdded: (account) => {
                        model.adoptConnection(account);
                        scheduleHostNameValidation();
                      },
                    })
                  : null,
              ],
            ),
      ]);
    },
  };
};
