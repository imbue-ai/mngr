// The first run's sign-in page (/start, specs/onboarding-tweaks): one line,
// Sign in, and "Use without an account". Sign in opens the browser sign-in;
// the account that lands either has workspaces (its home page) or gets its
// first cloud workspace started at once, and the page hands over to the
// creation page, which welcomes the user while the workspace is built. The
// sign-in's hand-off says how many workspaces the account has; one that did
// not say is asked about. "Use without an account" opens the create form on
// its run-on-this-computer preset.
//
// A first workspace that runs on this computer with backups, under an account
// that has no master password, raises the question of setting one
// (specs/master-password/spec.md, section 5.11). The page asks it as a step
// of its own before it sends the create; the form "Use without an account"
// opens asks nothing, there being no account.

import m from "mithril";
import { getAppContext } from "../../app-context";
import type { CreateFormDefaults, CreateSubmitResult } from "../../models/create";
import {
  fetchCreateFormDefaults,
  submitCreateRequest,
  withMasterPasswordAnswer,
  withMasterPasswordUnanswered,
} from "../../models/create";
import { fallbackErrorSentence } from "../../models/errors";
import type { FirstRunAccount, FirstRunStage } from "../../models/firstRun";
import {
  SETTING_UP_LINE,
  SIGN_IN_STAGE,
  accountOf,
  answerBackupsQuestion,
  askAboutBackups,
  cancelSignIn,
  firstNameOf,
  landAccount,
  landingVerdict,
  refuseCreate,
  retryCreate,
  settleLanding,
  startSignIn,
  welcomeHeading,
} from "../../models/firstRun";
import {
  REPORTING_DETAIL_BODY,
  fetchSigninLanding,
  markOnboardingComplete,
  recordErrorReportingConsent,
} from "../../models/onboarding";
import {
  BACKUPS_QUESTION_DETAILS,
  BACKUPS_QUESTION_HEADING,
  BACKUPS_QUESTION_LEARN_MORE_LABEL,
  BACKUPS_QUESTION_SHORT_SENTENCE,
  BackupsQuestionModel,
  NOT_NOW_LABEL,
  SET_MASTER_PASSWORD_LABEL,
} from "../../models/masterPassword";
import type { BackupsQuestionAnswer } from "../../models/masterPassword";
import { webLogin } from "../../models/webLogin";
import { INPUT_BASE } from "../components/constants";
import { accountHubRoute } from "../shell/classify";
import { createFormModal } from "./CreatePage";
import { CreateFormModel, createSubmitRefusal, isMasterPasswordRequiredRefusal } from "./create/form-model";

export const SIGN_IN_LINE_LEAD = "Reimagine";
export const SIGN_IN_LINE_REST = " your ";
export const SIGN_IN_LINE_SECOND = "personal computer";
export const SIGN_IN_LABEL = "Sign in";
export const WITHOUT_ACCOUNT_LABEL = "Use without an account";
/**
 * What a first-run control means, on hover or keyboard focus of its group: a white card like the page's popups,
 * above the control after a short delay, fading in as it rises a few pixels into place (it only fades for a reader
 * who asks for less motion). The bridge under it keeps the pointer's way from the control to the tip
 * hovered, so a link in the tip can be reached.
 */
const FIRST_RUN_TIP_CLASS =
  "invisible absolute bottom-full z-[110] mb-2 rounded-2xl bg-white px-4 py-3 text-left " +
  "type-body text-primary opacity-0 shadow-overlay translate-y-1.5 motion-reduce:translate-y-0 " +
  "transition-[opacity,visibility,translate] duration-150 ease-out " +
  "after:absolute after:inset-x-0 after:top-full after:h-2 after:content-[''] " +
  "group-hover:visible group-hover:opacity-100 group-hover:translate-y-0 group-hover:delay-150 " +
  "group-has-[:focus-visible]:visible group-has-[:focus-visible]:opacity-100 " +
  "group-has-[:focus-visible]:translate-y-0 group-has-[:focus-visible]:delay-150";

export const WITHOUT_ACCOUNT_TIP =
  "Your workspace runs on this computer. You\u2019ll need an account to share it or use it from your phone.";
export const REPORTING_LABEL = "Help improve Studio";
export const REPORTING_TIP_HEADING = "Report data to help improve Studio";
const PRIVACY_POLICY_URL = "https://imbue.com/privacy/";
export const SIGN_IN_MESSAGE = "Sign in to Imbue Studio, or create an account.";
export const TRY_AGAIN_LABEL = "Try again";

// CLEANUP: drop the landing wait (these two, `beginLanding`, the `landing` stage and the signin-landing route)
// once every tier's connector sends the workspace count on the sign-in hand-off.
/** How long the landing waits on the first record fetch before treating the account as new. */
export const SIGNIN_LANDING_WAIT_MS = 15000;
export const SIGNIN_LANDING_POLL_MS = 1000;

/**
 * Whether a cached defaults payload can still back a cloud create under the
 * account. The page reads the defaults when it mounts, before anyone has
 * signed in; a payload read under another account (or none) cannot name this
 * one for the create to run under.
 */
export function areDefaultsStale(defaults: CreateFormDefaults | null, accountId: string): boolean {
  return defaults === null || defaults.account?.user_id !== accountId;
}

/**
 * What the page says when the cloud create is refused: the refusal's own
 * sentence, which the create form shows too, or the fallback when it carries
 * none. A request that got no answer may still have been taken, so it claims
 * nothing about what was created.
 */
export function cloudCreateRefusal(result: CreateSubmitResult): string {
  if (result.status === 0) return "Imbue Studio didn't respond.";
  const reason = createSubmitRefusal(result, "").message;
  if (reason === "") return fallbackErrorSentence("Imbue Studio couldn't set up your workspace");
  return `Imbue Studio couldn't set up your workspace: ${/[.!?]$/.test(reason) ? reason : `${reason}.`}`;
}

/** The create form as the first workspace's create fills it in: its remote preset, or its local one when the
 * defaults say the first run is local. */
function firstRunForm(defaults: CreateFormDefaults, accountId: string): CreateFormModel {
  const model = new CreateFormModel();
  model.applyDefaults(defaults);
  model.accountId = accountId;
  model.applyPreset(defaults.is_first_run_local === true ? "local" : "remote");
  return model;
}

/** The first workspace's create under the account, submitted without the form. */
export function cloudCreateBody(defaults: CreateFormDefaults, accountId: string): Record<string, unknown> {
  return { ...firstRunForm(defaults, accountId).submitBody() };
}

/** Whether the first workspace's create raises the question of setting a master password, by the form's own rule. */
export function isFirstRunCreateAskingAboutBackups(defaults: CreateFormDefaults, accountId: string): boolean {
  return firstRunForm(defaults, accountId).isMasterPasswordQuestionRaised();
}

/** The account a finished browser sign-in reported, else the one the accounts frame lists; null if neither names one. */
function landedAccount(): FirstRunAccount | null {
  const entries = getAppContext().stores.accounts.accounts;
  const reportedEmail = webLogin.email;
  const listed = entries.find((entry) => reportedEmail !== "" && entry.email === reportedEmail) ?? entries[0];
  const userId = webLogin.userId !== "" ? webLogin.userId : (listed?.user_id ?? "");
  if (userId === "") return null;
  const entry = entries.find((candidate) => candidate.user_id === userId) ?? listed;
  return {
    userId,
    email: reportedEmail !== "" ? reportedEmail : (entry?.email ?? ""),
    displayName: entry?.display_name ?? "",
  };
}

export const StartPage: m.ClosureComponent = () => {
  let stage: FirstRunStage = SIGN_IN_STAGE;
  let defaults: CreateFormDefaults | null = null;
  let isFormOpen = false;
  // The account ids signed in when Sign in was pressed: one appearing later is the sign-in landing.
  let accountIdsAtSignIn = new Set<string>();
  let landingTimer: ReturnType<typeof setTimeout> | null = null;
  let isRemoved = false;
  // Set once the landed account is sent to its home page. The page can be drawn again before the route changes,
  // and by then the sign-in is dismissed: without this it would read as a landing that carried no count.
  let hasLeftForHome = false;
  let isReportingAllowed = true;
  const backupsQuestion = new BackupsQuestionModel();

  function setStage(next: FirstRunStage): void {
    stage = next;
    m.redraw();
  }

  function stopTimers(): void {
    if (landingTimer !== null) clearTimeout(landingTimer);
    landingTimer = null;
  }

  function loadDefaults(): void {
    fetchCreateFormDefaults(null, getAppContext().shell.accountId, true)
      .then((loaded) => {
        defaults = loaded;
      })
      .catch(() => undefined);
  }

  /** Either way on from this page records the checkbox as it stands, before anything else happens. */
  function saveReportingAnswer(): void {
    void recordErrorReportingConsent(isReportingAllowed).then((isRecorded) => {
      if (!isRecorded) console.warn("The error-reporting answer could not be saved");
    });
  }

  function signIn(): void {
    saveReportingAnswer();
    accountIdsAtSignIn = new Set(getAppContext().stores.accounts.accounts.map((entry) => entry.user_id));
    setStage(startSignIn(stage));
    void webLogin.start(SIGN_IN_MESSAGE);
  }

  /** While the browser sign-in is open, an account landing moves the page on; the modal closing without one goes back. */
  function syncSignIn(): void {
    if (stage.kind !== "signing-in" || hasLeftForHome) return;
    const accounts = getAppContext().stores.accounts.accounts;
    const isNewAccountListed = accounts.some((entry) => !accountIdsAtSignIn.has(entry.user_id));
    if (webLogin.state === "done" || (isNewAccountListed && !webLogin.isOpen)) {
      const account = landedAccount();
      // Read before the dismissal: a hand-off the poll never saw (the account showed up in the accounts list
      // after the modal was closed) carries no count.
      const verdict = landingVerdict(webLogin.state === "done" ? webLogin.activeWorkspaceCount : null);
      webLogin.noteSignedIn();
      webLogin.dismiss();
      if (account === null) {
        // Nothing names the account that landed, so no create can be owed under it.
        void markOnboardingComplete();
        getAppContext().shell.routeToHub();
        return;
      }
      getAppContext().shell.adoptAccount(account.userId);
      if (verdict === "home") {
        leaveForHome(account);
        return;
      }
      stage = landAccount(stage, account, verdict);
      if (stage.kind === "creating") submitCloudCreate(account);
      else beginLanding(account);
      return;
    }
    if (!webLogin.isOpen) stage = cancelSignIn(stage);
  }

  function beginLanding(account: FirstRunAccount): void {
    const deadline = Date.now() + SIGNIN_LANDING_WAIT_MS;
    const poll = async (): Promise<void> => {
      landingTimer = null;
      let verdict: Awaited<ReturnType<typeof fetchSigninLanding>> | null = null;
      try {
        verdict = await fetchSigninLanding(account.userId);
      } catch {
        // An unreachable backend is asked again until the deadline.
      }
      if (isRemoved || stage.kind !== "landing") return;
      if (verdict !== null && verdict.state === "done") {
        settleLandingWith(verdict.workspace_count > 0);
        return;
      }
      // A failed record fetch and a wait that runs out both read as a new
      // account: a first workspace strands nobody, while the bare home page
      // would skip the setup.
      if ((verdict !== null && verdict.state === "failed") || Date.now() >= deadline) {
        settleLandingWith(false);
        return;
      }
      landingTimer = setTimeout(() => void poll(), SIGNIN_LANDING_POLL_MS);
    };
    void poll();
  }

  /** An account that already has workspaces: the install is past onboarding, and its home page is where it goes. */
  function leaveForHome(account: FirstRunAccount): void {
    hasLeftForHome = true;
    void markOnboardingComplete();
    m.route.set(accountHubRoute(account.userId));
  }

  function settleLandingWith(hasWorkspaces: boolean): void {
    if (stage.kind !== "landing") return;
    if (hasWorkspaces) {
      leaveForHome(stage.account);
      return;
    }
    const next = settleLanding(stage, false);
    setStage(next);
    if (next.kind === "creating") submitCloudCreate(next.account);
  }

  function submitCloudCreate(account: FirstRunAccount): void {
    const fail = (message: string): void => {
      if (!isRemoved) setStage(refuseCreate(stage, message));
    };
    // A local first run needs the local probes the cloud-only read leaves out.
    const ready = (
      defaults !== null && !areDefaultsStale(defaults, account.userId)
        ? Promise.resolve(defaults)
        : fetchCreateFormDefaults(null, account.userId, true)
    ).then((loaded) =>
      loaded.is_first_run_local === true ? fetchCreateFormDefaults(null, account.userId, false) : loaded,
    );
    // The rejection handler belongs to the read it names: a submit that throws is caught as its own failure.
    void ready.then(
      async (loaded) => {
        defaults = loaded;
        if (isFirstRunCreateAskingAboutBackups(loaded, account.userId)) {
          if (!isRemoved) askBackupsQuestion(account);
          return;
        }
        try {
          const result = await submitCreateRequest(cloudCreateBody(loaded, account.userId));
          if (result.status === 202 && typeof result.data.operation_id === "string") {
            m.route.set(`/creating/${result.data.operation_id}`);
            return;
          }
          if (isMasterPasswordRequiredRefusal(result)) {
            // The account's answer moved since the page read it.
            defaults = withMasterPasswordUnanswered(loaded);
            if (!isRemoved) askBackupsQuestion(account);
            return;
          }
          fail(cloudCreateRefusal(result));
        } catch {
          fail(fallbackErrorSentence("Imbue Studio couldn't set up your workspace"));
        }
      },
      () => fail(fallbackErrorSentence("Imbue Studio couldn't load the options for your workspace")),
    );
  }

  /** Ask whether to set a master password, as a step of its own, and send the create once it is answered. */
  function askBackupsQuestion(account: FirstRunAccount): void {
    const noteAnswer = (answer: BackupsQuestionAnswer): void => {
      if (defaults !== null) defaults = withMasterPasswordAnswer(defaults, answer);
    };
    setStage(askAboutBackups(stage));
    backupsQuestion.ask(
      account.userId,
      (answer) => {
        noteAnswer(answer);
        if (isRemoved) return;
        const next = answerBackupsQuestion(stage);
        setStage(next);
        if (next.kind === "creating") submitCloudCreate(next.account);
      },
      () => noteAnswer("SET"),
    );
  }

  function retry(): void {
    const next = retryCreate(stage);
    setStage(next);
    if (next.kind === "creating") submitCloudCreate(next.account);
  }

  function signInView(): m.Children {
    const isBusy = stage.kind === "signing-in";
    return [
      m("h1", { id: "start-line", class: "first-run-headline text-center text-[clamp(56px,5.5cqw,88px)]" }, [
        m("span", { class: "first-run-reimagine" }, SIGN_IN_LINE_LEAD),
        SIGN_IN_LINE_REST,
        m("span", { class: "block" }, SIGN_IN_LINE_SECOND),
      ]),
      m(
        "button",
        {
          id: "start-sign-in",
          type: "button",
          class: "first-run-button mt-14 type-heading",
          disabled: isBusy,
          onclick: signIn,
        },
        SIGN_IN_LABEL,
      ),
      // The page's quieter choices at its foot: the reporting answer centred, the way past sign-in at the right.
      m("div", { class: "absolute bottom-8" }, reportingChoice()),
      m("div", { class: "group absolute bottom-8 right-8" }, [
        m(
          "button",
          {
            id: "start-without-account",
            type: "button",
            class: "first-run-link first-run-link--plain type-body",
            "aria-describedby": "start-without-account-tip",
            onclick: () => {
              saveReportingAnswer();
              isFormOpen = true;
            },
          },
          WITHOUT_ACCOUNT_LABEL,
        ),
        m(
          "div",
          { id: "start-without-account-tip", role: "tooltip", class: `${FIRST_RUN_TIP_CLASS} right-0 w-[300px]` },
          WITHOUT_ACCOUNT_TIP,
        ),
      ]),
    ];
  }

  /**
   * The error-reporting answer, at the page's foot: a checkbox that starts checked and its label, which toggles it;
   * what the answer means shows on hover or focus, with the privacy policy a click away.
   */
  function reportingChoice(): m.Children {
    return m("div", { class: "group relative flex items-center justify-center gap-2.5" }, [
      m("input", {
        id: "start-reporting-checkbox",
        type: "checkbox",
        class: "first-run-checkbox",
        "aria-describedby": "start-reporting-tip",
        checked: isReportingAllowed,
        onchange: (event: Event) => {
          isReportingAllowed = (event.target as HTMLInputElement).checked;
        },
      }),
      m(
        "label",
        { id: "start-reporting-label", for: "start-reporting-checkbox", class: "first-run-link first-run-link--plain type-body" },
        REPORTING_LABEL,
      ),
      m("div", { id: "start-reporting-tip", role: "tooltip", class: `${FIRST_RUN_TIP_CLASS} left-1/2 w-[400px] -translate-x-1/2` }, [
        m("p", { class: "type-label" }, REPORTING_TIP_HEADING),
        m("p", { class: "mt-3" }, REPORTING_DETAIL_BODY),
        m("p", { class: "mt-3" }, [
          "Our privacy policy is ",
          m("a", { class: "underline", href: PRIVACY_POLICY_URL, target: "_blank", rel: "noopener" }, "here"),
          ".",
        ]),
      ]),
    ]);
  }

  /** Signed in: the welcome the creation page carries on, with what the page is waiting on under it. */
  function signedInView(account: FirstRunAccount): m.Children {
    const heading = m(
      "h1",
      { id: "start-welcome", class: "first-run-title text-center" },
      welcomeHeading(firstNameOf(account)),
    );
    if (stage.kind === "refused") {
      return [
        heading,
        m("p", { id: "start-refused", class: "first-run-lead mt-2 max-w-[520px] text-center" }, stage.message),
        m(
          "button",
          { id: "start-retry", type: "button", class: "first-run-button mt-12 type-heading", onclick: retry },
          TRY_AGAIN_LABEL,
        ),
      ];
    }
    if (stage.kind === "asking") return [heading, backupsQuestionStep()];
    return [heading, m("p", { id: "start-setting-up", class: "first-run-lead mt-2 text-center" }, SETTING_UP_LINE)];
  }

  /** The question a first workspace on this computer raises, under the welcome: its two answers each go on to
   * the create. */
  function backupsQuestionStep(): m.Children {
    const field = (id: string, name: "password" | "confirmation", label: string): m.Children =>
      m("label", { class: "flex w-full flex-col gap-1.5 type-label" }, [
        label,
        m("input", {
          id,
          name,
          type: "password",
          autocomplete: "new-password",
          required: true,
          class: `w-full leading-tight rounded-md ${INPUT_BASE}`,
          disabled: backupsQuestion.isBusy,
          value: backupsQuestion.draft[name],
          oninput: (event: InputEvent) => {
            backupsQuestion.draft[name] = (event.target as HTMLInputElement).value;
          },
        }),
      ]);
    return m(
      "form",
      {
        id: "start-backups-question",
        class: "mt-6 flex w-full max-w-[440px] flex-col items-center gap-4",
        onsubmit: (event: Event) => {
          event.preventDefault();
          void backupsQuestion.setPassword();
        },
      },
      [
        // The question and its sentence read as one: the sentence stands close under its heading.
        m("div", { class: "flex flex-col gap-2" }, [
          m("p", { class: "first-run-lead first-run-lead--strong text-center" }, BACKUPS_QUESTION_HEADING),
          // One line on what the password is for; the rest shows over "Learn more" on hover or focus, as the
          // sign-in page's tips do. The line may run a little past the fields' edges, so the link ends it and
          // its tip stands clear of the sentence.
          m("div", { id: "start-backups-question-line", class: "-mx-6 text-center type-body" }, [
            `${BACKUPS_QUESTION_SHORT_SENTENCE} `,
            m("span", { class: "group relative inline-block" }, [
              m(
                "button",
                {
                  id: "start-backups-question-learn-more",
                  type: "button",
                  class: "first-run-link first-run-link--inline",
                  "aria-describedby": "start-backups-question-details",
                },
                BACKUPS_QUESTION_LEARN_MORE_LABEL,
              ),
              m(
                "div",
                {
                  id: "start-backups-question-details",
                  role: "tooltip",
                  class: `${FIRST_RUN_TIP_CLASS} left-1/2 flex w-[360px] -translate-x-1/2 flex-col gap-2`,
                },
                BACKUPS_QUESTION_DETAILS.map((detail) => m("p", detail)),
              ),
            ]),
          ]),
        ]),
        field("start-backups-question-password", "password", "Master password"),
        field("start-backups-question-confirm", "confirmation", "Type it again"),
        backupsQuestion.error
          ? m(
              "p",
              { id: "start-backups-question-error", role: "alert", class: "text-center type-body text-important" },
              backupsQuestion.error,
            )
          : null,
        m("div", { class: "mt-2 flex w-full items-center justify-between gap-3" }, [
          m(
            "button",
            {
              id: "start-backups-question-decline",
              type: "button",
              class: "first-run-button first-run-button--secondary first-run-button--control",
              disabled: backupsQuestion.isBusy,
              onclick: () => void backupsQuestion.decline(),
            },
            NOT_NOW_LABEL,
          ),
          m(
            "button",
            {
              id: "start-backups-question-set",
              type: "submit",
              class: "first-run-button first-run-button--control",
              disabled: backupsQuestion.isBusy,
            },
            SET_MASTER_PASSWORD_LABEL,
          ),
        ]),
      ],
    );
  }

  return {
    oninit() {
      loadDefaults();
    },
    onupdate() {
      syncSignIn();
    },
    onremove() {
      isRemoved = true;
      stopTimers();
    },
    view() {
      const account = accountOf(stage);
      return m(
        "div",
        {
          id: "start-flow",
          "data-stage": stage.kind,
          class: "first-run light relative flex min-h-full w-full flex-col [container-type:inline-size] items-center justify-center px-6 py-16",
        },
        [
          m(
            "div",
            { key: "start-content", class: "contents" },
            account === null ? signInView() : signedInView(account),
          ),
          ...(isFormOpen
            ? [createFormModal({
                key: "start-create-form",
                id: "start-create-form",
                onClose: () => {
                  isFormOpen = false;
                },
                initialPreset: "local",
                backdrop: "wash",
                onSubmitted: (operationId: string) => {
                  isFormOpen = false;
                  m.route.set(`/creating/${operationId}`);
                },
              })]
            : []),
        ],
      );
    },
  };
};
