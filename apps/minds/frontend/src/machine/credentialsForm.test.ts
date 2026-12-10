import { describe, expect, it } from "vitest";
import { awsCatalogService, catalogService } from "../platform/machine/fixtures.testing";
import type { CatalogService } from "../platform/machine/operations";
import { DEFAULT_ACCOUNT } from "./accounts";
import {
  blankCredentialLabels,
  buildServiceSignIn,
  connectActionFor,
  credentialParametersOf,
  describeCredentialInputs,
  hasCredentialAlternative,
  humanizeParameterName,
  isCredentialFormComplete,
  manualCredentialsPromptFor,
  typedCredentialValues,
  typedCredentialsAccount,
} from "./credentialsForm";
import { NEW_ACCOUNT_FORM_VALUE } from "./predefinedDialog";
import type { ServiceSignIn } from "./views";

const AWS_PARAMETERS = [
  { name: "access-key-id", label: "Access key id" },
  { name: "secret-access-key", label: "Secret access key" },
];
const TOKEN_PARAMETER = { name: "token", label: "Token" };

const BROWSER_SIGN_IN: ServiceSignIn = {
  is_browser_supported: true,
  credential_parameters: [],
  is_account_name_required: false,
  is_browser_sign_in_missing: false,
};

function credentialsSignIn(overrides: Partial<ServiceSignIn> = {}): ServiceSignIn {
  return {
    is_browser_supported: false,
    credential_parameters: AWS_PARAMETERS,
    is_account_name_required: false,
    is_browser_sign_in_missing: false,
    ...overrides,
  };
}

/** Slack as a service connected the way `fields` and `isBrowserSupported` say. */
function slackService(isBrowserSupported: boolean, fields: string[]): CatalogService {
  return catalogService({
    sign_in: { is_browser_supported: isBrowserSupported, is_system_browser_supported: false, credential_fields: fields },
  });
}

describe("the label of a credential field", () => {
  it.each([
    ["access-key-id", "Access key id"],
    ["secret-access-key", "Secret access key"],
    ["api_key", "Api key"],
    ["token", "Token"],
  ])("reads %s as %s", (name, label) => {
    expect(humanizeParameterName(name)).toBe(label);
  });

  it("gives each field of the catalog one labelled input, in the catalog's order", () => {
    expect(credentialParametersOf(["access-key-id", "secret-access-key"])).toEqual(AWS_PARAMETERS);
  });
});

describe("how a service's next account is connected", () => {
  it("leaves a browser service to its sign-in, with nothing to type", () => {
    expect(buildServiceSignIn(catalogService(), false, true)).toEqual(BROWSER_SIGN_IN);
  });

  it("carries the token a browser service takes as well, as the other way to connect it", () => {
    const signIn = buildServiceSignIn(slackService(true, ["token"]), false, true);

    expect(signIn).toEqual({ ...BROWSER_SIGN_IN, credential_parameters: [TOKEN_PARAMETER] });
    // Connecting still signs in.
    expect(connectActionFor(signIn)).toBe("browser_sign_in");
    expect(hasCredentialAlternative(signIn)).toBe(true);
  });

  it("asks a further account of such a service for a name, since a token cannot say whose it is", () => {
    expect(buildServiceSignIn(slackService(true, ["token"]), true, true).is_account_name_required).toBe(true);
  });

  it("offers no other way to connect a service that only signs in, or one that only takes typed values", () => {
    expect(hasCredentialAlternative(BROWSER_SIGN_IN)).toBe(false);
    expect(hasCredentialAlternative(credentialsSignIn())).toBe(false);
  });

  it("carries the inputs a service with no browser sign-in asks for", () => {
    const signIn = buildServiceSignIn(awsCatalogService(), false, true);

    expect(signIn.is_browser_supported).toBe(false);
    expect(signIn.credential_parameters).toEqual(AWS_PARAMETERS);
    // AWS has no account yet, so the next one is the unnamed default.
    expect(signIn.is_account_name_required).toBe(false);
  });

  it("asks a further account of a service with no browser sign-in for a name", () => {
    const signIn = buildServiceSignIn(awsCatalogService(), true, true);

    expect(signIn.is_browser_supported).toBe(false);
    expect(signIn.is_account_name_required).toBe(true);
  });

  it("offers no inputs for a service with no browser sign-in and nothing to ask for", () => {
    const signIn = buildServiceSignIn(slackService(false, []), false, true);

    expect(signIn.is_browser_supported).toBe(false);
    expect(signIn.credential_parameters).toEqual([]);
    expect(connectActionFor(signIn)).toBe("unconnectable");
  });
});

describe("how a service's next account is connected on a client with no browser to sign in with", () => {
  it("offers the form of a service that signs in through a browser and also takes typed values", () => {
    const signIn = buildServiceSignIn(slackService(true, ["token"]), false, false);

    expect(signIn).toEqual({
      is_browser_supported: false,
      credential_parameters: [TOKEN_PARAMETER],
      is_account_name_required: false,
      is_browser_sign_in_missing: true,
    });
    expect(connectActionFor(signIn)).toBe("credential_form");
  });

  it("names a further account of such a service, as of any service whose credentials are typed", () => {
    expect(buildServiceSignIn(slackService(true, ["token"]), true, false).is_account_name_required).toBe(true);
  });

  it("cannot connect a service that signs in through a browser and takes nothing typed, and says the sign-in is what is missing", () => {
    const signIn = buildServiceSignIn(slackService(true, []), false, false);

    expect(signIn.is_browser_sign_in_missing).toBe(true);
    expect(connectActionFor(signIn)).toBe("unconnectable");
  });

  it("connects a service with no browser sign-in as every client does", () => {
    expect(buildServiceSignIn(awsCatalogService(), false, false)).toEqual(
      buildServiceSignIn(awsCatalogService(), false, true),
    );
  });
});

describe("connect action", () => {
  it("sends a browser service to the sign-in and a credential service to the form", () => {
    expect(connectActionFor(BROWSER_SIGN_IN)).toBe("browser_sign_in");
    expect(connectActionFor(credentialsSignIn())).toBe("credential_form");
  });

  it("offers nothing for a service with no sign-in and no inputs to ask for", () => {
    expect(connectActionFor(credentialsSignIn({ credential_parameters: [] }))).toBe("unconnectable");
  });

  it("holds the form back until every value, and any name it needs, is there", () => {
    const signIn = credentialsSignIn();
    expect(isCredentialFormComplete(signIn, { "access-key-id": "AKIA" }, "")).toBe(false);
    expect(isCredentialFormComplete(signIn, { "access-key-id": "AKIA", "secret-access-key": "   " }, "")).toBe(false);
    expect(isCredentialFormComplete(signIn, { "access-key-id": "AKIA", "secret-access-key": "s3cret" }, "")).toBe(true);
    const named = credentialsSignIn({ is_account_name_required: true });
    const values = { "access-key-id": "AKIA", "secret-access-key": "s3cret" };
    expect(isCredentialFormComplete(named, values, "")).toBe(false);
    expect(isCredentialFormComplete(named, values, "work")).toBe(true);
  });
});

describe("how the copy names what a credentials form asks for", () => {
  it("names one value with an article and several as a list", () => {
    expect(describeCredentialInputs([TOKEN_PARAMETER])).toEqual({
      nounPhrase: "a token",
      pronoun: "it",
      verb: "Paste",
      demonstrative: "this token",
    });
    expect(describeCredentialInputs([{ name: "api-key", label: "Api key" }]).nounPhrase).toBe("an api key");
    expect(describeCredentialInputs(AWS_PARAMETERS)).toEqual({
      nounPhrase: "the access key id and secret access key",
      pronoun: "them",
      verb: "Enter",
      demonstrative: "these values",
    });
  });
});

describe("the credentials form of a grant dialog", () => {
  it("asks a service with no browser sign-in for the values its catalog entry names, and says why", () => {
    const prompt = manualCredentialsPromptFor(slackService(false, ["access-key-id", "secret-access-key"]), "Slack", true);

    expect(prompt?.parameters).toEqual(AWS_PARAMETERS);
    expect(prompt?.message).toBe(
      "Slack does not support browser sign-in, so Imbue Studio needs the access key id and secret access key. " +
        "Get them from Slack, then Approve stores them and grants the permission.",
    );
    expect(prompt?.message).not.toContain("latchkey");
  });

  it("offers a browser service its form as the alternative, without claiming it cannot sign in", () => {
    const prompt = manualCredentialsPromptFor(slackService(true, ["token"]), "Slack", true);

    expect(prompt?.parameters).toEqual([TOKEN_PARAMETER]);
    expect(prompt?.message).toBe(
      "Imbue Studio needs a token for Slack. Get it from Slack, then Approve stores it and grants the permission.",
    );
  });

  it("offers a browser service with nothing to type no form at all", () => {
    expect(manualCredentialsPromptFor(slackService(true, []), "Slack", true)).toBeNull();
  });

  it("asks for a browser service's typed values on a client with no browser to sign in with, without claiming the service cannot sign in", () => {
    const prompt = manualCredentialsPromptFor(slackService(true, ["token"]), "Slack", false);

    expect(prompt).toEqual({
      parameters: [TOKEN_PARAMETER],
      message:
        "Imbue Studio needs a token for Slack. Get it from Slack, then Approve stores it and grants the permission.",
    });
  });

  it("says a browser service with nothing to type cannot be set up, on a client with no browser to sign in with", () => {
    expect(manualCredentialsPromptFor(slackService(true, []), "Slack", false)).toEqual({
      parameters: [],
      message: "Imbue Studio can't set up Slack from here yet. You can deny this request -- the agent is told.",
    });
  });

  it("says a service with neither a browser sign-in nor a value to type cannot be set up", () => {
    expect(manualCredentialsPromptFor(slackService(false, []), "Slack", true)).toEqual({
      parameters: [],
      message: "Imbue Studio can't set up Slack from here yet. You can deny this request -- the agent is told.",
    });
  });
});

describe("the account typed credentials are stored under", () => {
  it("is the selected account", () => {
    expect(typedCredentialsAccount("alice@x", "", false, NEW_ACCOUNT_FORM_VALUE)).toBe("alice@x");
    expect(typedCredentialsAccount(DEFAULT_ACCOUNT, "", false, NEW_ACCOUNT_FORM_VALUE)).toBe(DEFAULT_ACCOUNT);
  });

  it("is the unnamed default for a service's first account", () => {
    expect(typedCredentialsAccount(NEW_ACCOUNT_FORM_VALUE, "", false, NEW_ACCOUNT_FORM_VALUE)).toBe(DEFAULT_ACCOUNT);
  });

  it("is the name the user typed, trimmed, once the service has an account", () => {
    expect(typedCredentialsAccount(NEW_ACCOUNT_FORM_VALUE, "  bob@x  ", true, NEW_ACCOUNT_FORM_VALUE)).toBe("bob@x");
  });

  it("is empty when a name is needed and none was typed, which is what stops the approval", () => {
    expect(typedCredentialsAccount(NEW_ACCOUNT_FORM_VALUE, "", true, NEW_ACCOUNT_FORM_VALUE)).toBe("");
  });
});

describe("the values a credentials form sends", () => {
  it("are one for each field, with the whitespace around a pasted value removed", () => {
    const values = { "access-key-id": "AKIA-72f1", "secret-access-key": "  shh-91ba  " };

    expect(typedCredentialValues(AWS_PARAMETERS, values)).toEqual({
      "access-key-id": "AKIA-72f1",
      "secret-access-key": "shh-91ba",
    });
  });

  it.each(["", "   "])("name the field a blank value (%j) was left for", (blankValue) => {
    const values = { "access-key-id": "AKIA-72f1", "secret-access-key": blankValue };

    expect(blankCredentialLabels(AWS_PARAMETERS, values)).toEqual(["Secret access key"]);
  });

  it("name the field no value was supplied for", () => {
    expect(blankCredentialLabels(AWS_PARAMETERS, { "access-key-id": "AKIA-72f1" })).toEqual(["Secret access key"]);
  });

  it("name no field when every value is there", () => {
    const values = { "access-key-id": "AKIA-72f1", "secret-access-key": "shh-91ba" };

    expect(blankCredentialLabels(AWS_PARAMETERS, values)).toEqual([]);
  });

  describe("for fields named as something every object inherits", () => {
    const parameters = [
      { name: "constructor", label: "Constructor" },
      { name: "__proto__", label: "Proto" },
    ];
    const signIn = credentialsSignIn({ credential_parameters: parameters });

    it("are blank until a value is typed", () => {
      expect(blankCredentialLabels(parameters, {})).toEqual(["Constructor", "Proto"]);
      expect(Object.entries(typedCredentialValues(parameters, {}))).toEqual([
        ["constructor", ""],
        ["__proto__", ""],
      ]);
      expect(isCredentialFormComplete(signIn, {}, "")).toBe(false);
    });

    it("are what was typed for them", () => {
      const values: Record<string, string> = Object.fromEntries([
        ["constructor", " ctor-41c9 "],
        ["__proto__", "proto-77e2"],
      ]);

      expect(blankCredentialLabels(parameters, values)).toEqual([]);
      expect(Object.entries(typedCredentialValues(parameters, values))).toEqual([
        ["constructor", "ctor-41c9"],
        ["__proto__", "proto-77e2"],
      ]);
      expect(isCredentialFormComplete(signIn, values, "")).toBe(true);
    });
  });
});
