import { describe, expect, it } from "vitest";
import { catalogService, machineCatalog, machineSnapshot, permissionRequest } from "../platform/machine/fixtures.testing";
import type { CatalogService, MachineCatalog, MachineSnapshot, PermissionRequest } from "../platform/machine/operations";
import {
  baseApiUrlForDomain,
  buildCustomServiceDialog,
  customServiceConnect,
  customServiceCredentialsPrompt,
  customServiceName,
  domainWarning,
  isCustomServiceUnconnectable,
  readCustomServicePayload,
} from "./customServiceDialog";
import { NO_COMPUTER } from "./thisComputer";
import type { ThisComputer } from "./thisComputer";
import { thisComputer } from "./thisComputer.testing";
import type { CustomServicePermissionDetail, DomainWarning } from "./views";

const DOMAIN = "api.example.com";
const SERVICE_NAME = "custom_https_api_example_com";

const THIS_DEVICE_ID = "desktop-this-4417";
const OTHER_DEVICE_ID = "desktop-other-9026";
const THIS_DESKTOP = { device_id: THIS_DEVICE_ID, is_this_computer: true };

/** The names latchkey admits for a service. */
const LATCHKEY_NAME_PATTERN = /^[a-z0-9][a-z0-9_-]*$/;

interface RequestOptions {
  domain?: string;
  scheme?: string;
  /** The flow of the request's browser sign-in, or null for a request that names none. */
  loginFlow?: string | null;
  header?: string;
  credentialInstructions?: string;
  proxy?: boolean;
}

function customServiceRequest(options: RequestOptions = {}): PermissionRequest {
  const domain = options.domain ?? DOMAIN;
  const loginFlow = options.loginFlow === undefined ? "cookie-capture" : options.loginFlow;
  return permissionRequest({
    kind: "custom-service",
    rationale: "needs the widget API",
    payload: {
      domain,
      scheme: options.scheme ?? "https",
      ...(loginFlow === null
        ? {}
        : {
            login: {
              url: `https://${domain}/login`,
              flow: loginFlow,
              flow_params: { cookieKeys: ["session"], cookieUrl: `https://${domain}/` },
            },
          }),
      ...(options.header === undefined ? {} : { header: options.header }),
      ...(options.credentialInstructions === undefined
        ? {}
        : { credential_instructions: options.credentialInstructions }),
      ...(options.proxy === undefined ? {} : { proxy: options.proxy }),
    },
  });
}

interface RegistrationOptions {
  /** The registration's browser sign-in, or null for a service whose credentials are typed. */
  login?: NonNullable<CatalogService["registration"]>["login"];
  credentialHeader?: string | null;
  credentialFields?: string[];
  isSystemBrowserSupported?: boolean;
}

/** The service as an earlier approval registered it on the machine. */
function registeredService(options: RegistrationOptions = {}): CatalogService {
  const login = options.login ?? null;
  return catalogService({
    name: SERVICE_NAME,
    display_name: `https://${DOMAIN}`,
    kind: "REGISTERED",
    scopes: [],
    sign_in: {
      is_browser_supported: login !== null,
      is_system_browser_supported: options.isSystemBrowserSupported ?? false,
      credential_fields: options.credentialFields ?? (login === null ? ["token"] : []),
    },
    registration: { origin: `https://${DOMAIN}`, login, credential_header: options.credentialHeader ?? null },
  });
}

const SSO_LOGIN = { url: "https://api.example.com/sso", flow: "cookie-capture", flow_params: { cookieKeys: ["session"] } };

interface DialogInputs {
  request?: PermissionRequest;
  snapshot?: MachineSnapshot;
  catalog?: MachineCatalog;
  computer?: ThisComputer;
  /** Whether the client has a browser to sign in with; true unless given. */
  hasBrowserSignIn?: boolean;
}

function customServiceDetail(inputs: DialogInputs = {}): CustomServicePermissionDetail {
  return buildCustomServiceDialog(
    inputs.request ?? customServiceRequest(),
    inputs.snapshot ?? machineSnapshot(),
    inputs.catalog ?? machineCatalog([]),
    inputs.computer ?? NO_COMPUTER,
    inputs.hasBrowserSignIn ?? true,
  );
}

describe("the dialog of a custom-service request", () => {
  it("carries only the domain, the origin, the sign-in's page and the rationale", () => {
    const request = customServiceRequest();

    const detail = customServiceDetail({ request });

    expect(detail.request_id).toBe(request.request_id);
    expect(detail.domain).toBe("api.example.com");
    expect(detail.is_already_registered).toBe(false);
    // `example.com` is a reserved name, and the dialog says so.
    expect(detail.domain_warning).toBe("unreachable");
    expect(detail.base_api_url).toBe("https://api.example.com/");
    expect(detail.login_url).toBe("https://api.example.com/login");
    expect(detail.rationale).toBe("needs the widget API");
    // The label is the domain, so an agent cannot present the connection as something else.
    expect("display_name" in detail).toBe(false);
  });

  it("has no sign-in page for a request that names no sign-in", () => {
    expect(customServiceDetail({ request: customServiceRequest({ loginFlow: null }) }).login_url).toBeNull();
  });

  it("names the sign-in the machine's own registration runs, not the one the request guessed", () => {
    const detail = customServiceDetail({ catalog: machineCatalog([registeredService({ login: SSO_LOGIN })]) });

    expect(detail.is_already_registered).toBe(true);
    expect(detail.login_url).toBe("https://api.example.com/sso");
  });

  it("has no sign-in page for a service registered without one, whatever the request says", () => {
    const detail = customServiceDetail({
      request: customServiceRequest({ loginFlow: "cookie-capture" }),
      catalog: machineCatalog([registeredService({ login: null })]),
    });

    expect(detail.is_already_registered).toBe(true);
    expect(detail.login_url).toBeNull();
    expect(detail.is_capture_login).toBe(false);
  });

  it("does not count another origin's registration as this request's", () => {
    const request = customServiceRequest({ scheme: "http" });

    const detail = customServiceDetail({ request, catalog: machineCatalog([registeredService({ login: SSO_LOGIN })]) });

    expect(detail.is_already_registered).toBe(false);
    expect(detail.login_url).toBe("https://api.example.com/login");
  });

  it("shows an http service as http, and warns of nothing for a private network's own subdomain", () => {
    const request = customServiceRequest({ domain: "intranet.acme-widgets.com", scheme: "http", loginFlow: null });

    const detail = customServiceDetail({ request });

    expect(detail.base_api_url).toBe("http://intranet.acme-widgets.com/");
    expect(detail.domain_warning).toBeNull();
  });
});

describe("the dialog of a custom-service request on a client with no browser to sign in with", () => {
  it("cannot connect a service the request would sign in to through a browser, and says so", () => {
    const detail = customServiceDetail({ hasBrowserSignIn: false });

    expect(detail.login_url).toBeNull();
    expect(detail.credential_header).toBeNull();
    expect(detail.is_capture_login).toBe(false);
    expect(detail.unconnectable_reason).toBe(
      "Imbue Studio can't set up api.example.com from here yet. You can deny this request -- the agent is told.",
    );
  });

  it("connects a service whose request names no sign-in by its typed credentials, as every client does", () => {
    const request = customServiceRequest({ loginFlow: null });

    expect(customServiceDetail({ request, hasBrowserSignIn: false })).toEqual(
      customServiceDetail({ request, hasBrowserSignIn: true }),
    );
  });

  it("types the credentials of a registered service that takes them beside its sign-in", () => {
    const catalog = machineCatalog([registeredService({ login: SSO_LOGIN, credentialFields: ["token"] })]);

    const detail = customServiceDetail({ catalog, hasBrowserSignIn: false });

    expect(detail.unconnectable_reason).toBeNull();
    expect(detail.login_url).toBeNull();
    expect(detail.credential_header).toBe("Authorization: Bearer {token}");
  });

  it.each<{ name: string; hasBrowserSignIn: boolean; fields: string[]; connect: string }>([
    { name: "a client with a browser", hasBrowserSignIn: true, fields: [], connect: "BROWSER_SIGN_IN" },
    { name: "a client with none, for a service that takes typed values", hasBrowserSignIn: false, fields: ["token"], connect: "TYPED_CREDENTIALS" },
    { name: "a client with none, for a service that takes nothing typed", hasBrowserSignIn: false, fields: [], connect: "NEEDS_BROWSER_SIGN_IN" },
  ])("connects a registered service with a sign-in from $name by $connect", ({ hasBrowserSignIn, fields, connect }) => {
    const service = registeredService({ login: SSO_LOGIN, credentialFields: fields });

    expect(customServiceConnect(service, readCustomServicePayload(customServiceRequest()), hasBrowserSignIn)).toBe(connect);
  });

  it("asks for a registered service's credentials without claiming it has no sign-in", () => {
    const service = registeredService({ login: SSO_LOGIN, credentialFields: ["token"] });

    const prompt = customServiceCredentialsPrompt(service, readCustomServicePayload(customServiceRequest()));

    expect(prompt.message).toBe(
      "Imbue Studio needs the credentials for api.example.com. Get them from the provider and fill them in -- " +
        "Approve stores them and creates the connection.",
    );
  });
});

describe("the header a custom service's typed token is sent under", () => {
  it("is the one the request names, for a service being created", () => {
    const request = customServiceRequest({ loginFlow: null, header: "X-Api-Key: {token}" });

    expect(customServiceDetail({ request }).credential_header).toBe("X-Api-Key: {token}");
  });

  it("is the registration's own for a service the machine has, whatever the request names", () => {
    const detail = customServiceDetail({
      request: customServiceRequest({ loginFlow: null }),
      catalog: machineCatalog([registeredService({ credentialHeader: "X-Api-Key: {token}" })]),
    });

    expect(detail.credential_header).toBe("X-Api-Key: {token}");
  });

  it("is the bearer default when none is named, and absent when a browser sign-in applies", () => {
    expect(customServiceDetail({ request: customServiceRequest({ loginFlow: null }) }).credential_header).toBe(
      "Authorization: Bearer {token}",
    );
    expect(customServiceDetail({ request: customServiceRequest() }).credential_header).toBeNull();
  });

  it("is the bearer default for a registered service that named none", () => {
    const detail = customServiceDetail({
      request: customServiceRequest({ loginFlow: null, header: "X-Api-Key: {token}" }),
      catalog: machineCatalog([registeredService()]),
    });

    expect(detail.credential_header).toBe("Authorization: Bearer {token}");
  });
});

describe("which browser a custom service's sign-in opens", () => {
  it.each([
    { flow: "mcp", isSupported: true },
    { flow: "cookie-capture", isSupported: false },
    { flow: "token-capture", isSupported: false },
  ])("reads a service still to be created off the request's $flow flow", ({ flow, isSupported }) => {
    const detail = customServiceDetail({ request: customServiceRequest({ loginFlow: flow }) });

    expect(detail.is_system_browser_login_supported).toBe(isSupported);
  });

  it("is not the system browser for a request with no sign-in", () => {
    const detail = customServiceDetail({ request: customServiceRequest({ loginFlow: null }) });

    expect(detail.is_system_browser_login_supported).toBe(false);
  });

  it("is what the machine reports for a registered service, not what the request's flow would say", () => {
    const request = customServiceRequest({ loginFlow: "mcp" });
    const captured = machineCatalog([registeredService({ login: SSO_LOGIN, isSystemBrowserSupported: false })]);
    const systemBrowser = machineCatalog([registeredService({ login: SSO_LOGIN, isSystemBrowserSupported: true })]);

    expect(customServiceDetail({ request, catalog: captured }).is_system_browser_login_supported).toBe(false);
    expect(customServiceDetail({ request, catalog: systemBrowser }).is_system_browser_login_supported).toBe(true);
  });
});

describe("whether a custom service's sign-in captures what its website holds", () => {
  it.each([
    { flow: "cookie-capture", isCapture: true },
    { flow: "token-capture", isCapture: true },
    { flow: "mcp", isCapture: false },
  ])("reads a service still to be created off the request's $flow flow", ({ flow, isCapture }) => {
    expect(customServiceDetail({ request: customServiceRequest({ loginFlow: flow }) }).is_capture_login).toBe(
      isCapture,
    );
  });

  it("does not for a request with no sign-in", () => {
    expect(customServiceDetail({ request: customServiceRequest({ loginFlow: null }) }).is_capture_login).toBe(false);
  });

  it.each([
    { flow: "cookie-capture", isCapture: true },
    { flow: "token-capture", isCapture: true },
    { flow: "mcp", isCapture: false },
    { flow: "a-flow-of-a-later-latchkey", isCapture: false },
  ])("reads a registered service off its registration's $flow flow", ({ flow, isCapture }) => {
    const catalog = machineCatalog([registeredService({ login: { ...SSO_LOGIN, flow } })]);

    const detail = customServiceDetail({ request: customServiceRequest({ loginFlow: null }), catalog });

    expect(detail.is_capture_login).toBe(isCapture);
  });

  it("says nothing of the request's own sign-in for a service registered without one", () => {
    const detail = customServiceDetail({
      request: customServiceRequest({ loginFlow: "cookie-capture" }),
      catalog: machineCatalog([registeredService({ login: null })]),
    });

    expect(detail.is_capture_login).toBe(false);
  });
});

describe("the proxy of a custom-service request's dialog", () => {
  const computer = thisComputer(THIS_DEVICE_ID);

  it("carries the proxy a workspace on a machine of its own asked for", () => {
    const detail = customServiceDetail({
      request: customServiceRequest({ proxy: true }),
      snapshot: machineSnapshot({ is_store_shared: false }),
      computer,
    });

    // The service does not exist yet, so its route is the machine itself.
    expect(detail.proxy).toEqual({ resulting_route: [THIS_DEVICE_ID, "self"], desktops: [THIS_DESKTOP] });
  });

  it("puts this computer ahead of a route left from an earlier connection", () => {
    const detail = customServiceDetail({
      request: customServiceRequest({ proxy: true }),
      snapshot: machineSnapshot({
        is_store_shared: false,
        routes: [{ service: SERVICE_NAME, route: [OTHER_DEVICE_ID, "self"] }],
      }),
      computer,
    });

    expect(detail.proxy).toEqual({
      resulting_route: [THIS_DEVICE_ID, OTHER_DEVICE_ID, "self"],
      desktops: [THIS_DESKTOP, { device_id: OTHER_DEVICE_ID, is_this_computer: false }],
    });
  });

  it("carries no proxy when the route already names this computer", () => {
    const detail = customServiceDetail({
      request: customServiceRequest({ proxy: true }),
      snapshot: machineSnapshot({
        is_store_shared: false,
        routes: [{ service: SERVICE_NAME, route: [OTHER_DEVICE_ID, THIS_DEVICE_ID] }],
      }),
      computer,
    });

    expect(detail.proxy).toBeNull();
  });

  it("carries no proxy when the request asks for none", () => {
    const detail = customServiceDetail({
      request: customServiceRequest({ proxy: false }),
      snapshot: machineSnapshot({ is_store_shared: false }),
      computer,
    });

    expect(detail.proxy).toBeNull();
  });

  it("carries no proxy for a workspace on this computer", () => {
    const detail = customServiceDetail({
      request: customServiceRequest({ proxy: true }),
      snapshot: machineSnapshot({ is_store_shared: true }),
      computer,
    });

    expect(detail.proxy).toBeNull();
  });
});

describe("the credentials form of a registered custom service", () => {
  it("asks for the token the registered service takes", () => {
    const payload = readCustomServicePayload(customServiceRequest({ loginFlow: null }));

    const prompt = customServiceCredentialsPrompt(registeredService(), payload);

    expect(prompt.parameters.map((parameter) => parameter.name)).toEqual(["token"]);
    expect(prompt.message).toBe(
      "api.example.com has no browser sign-in, so Imbue Studio needs its credentials. Get them from the " +
        "provider and fill them in -- Approve stores them and creates the connection.",
    );
  });

  it("asks for one token whatever header the registration sends it under", () => {
    const payload = readCustomServicePayload(customServiceRequest({ loginFlow: null, header: "X-Api-Key: {token}" }));

    const prompt = customServiceCredentialsPrompt(registeredService({ credentialHeader: "X-Api-Key: {token}" }), payload);

    expect(prompt.parameters).toEqual([{ name: "token", label: "Token" }]);
  });

  it("carries the agent's note on where the credential is found", () => {
    const instructions = "Settings -> Apps -> API token; copy the token that starts with pk_.";
    const payload = readCustomServicePayload(
      customServiceRequest({ loginFlow: null, credentialInstructions: instructions }),
    );

    expect(customServiceCredentialsPrompt(registeredService(), payload).instructions).toBe(instructions);
  });

  it("has no instructions when the agent gave none", () => {
    const payload = readCustomServicePayload(customServiceRequest({ loginFlow: null }));

    expect(customServiceCredentialsPrompt(registeredService(), payload).instructions).toBeNull();
  });

  it("says the service cannot be set up when there is nothing to ask for", () => {
    const payload = readCustomServicePayload(customServiceRequest({ loginFlow: null }));

    const prompt = customServiceCredentialsPrompt(registeredService({ credentialFields: [] }), payload);

    expect(prompt.parameters).toEqual([]);
    expect(prompt.message).toBe(
      "Imbue Studio can't set up api.example.com from here yet. You can deny this request -- the agent is told.",
    );
  });
});

describe("whether a custom-service request's dialog offers no way to connect", () => {
  const payload = readCustomServicePayload(customServiceRequest({ loginFlow: null }));

  it("does for a registered service with no sign-in and nothing to ask for", () => {
    const catalog = machineCatalog([registeredService({ credentialFields: [] })]);

    expect(isCustomServiceUnconnectable(catalog, payload)).toBe(true);
  });

  it("does not for a registered service with a token to type", () => {
    const catalog = machineCatalog([registeredService({ credentialFields: ["token"] })]);

    expect(isCustomServiceUnconnectable(catalog, payload)).toBe(false);
  });

  it("does not for a registered service with a browser sign-in", () => {
    const catalog = machineCatalog([registeredService({ login: SSO_LOGIN, credentialFields: [] })]);

    expect(isCustomServiceUnconnectable(catalog, payload)).toBe(false);
  });

  it("does not for a service the machine does not have yet", () => {
    expect(isCustomServiceUnconnectable(machineCatalog([]), payload)).toBe(false);
  });
});

describe("why a domain deserves a second look", () => {
  const cases: [string, DomainWarning | null][] = [
    // Ordinary public names, including a private network's own subdomain.
    ["api.example.io", null],
    ["intranet.acme-widgets.com", null],
    ["a.b.c.co.uk", null],
    // Reserved names nothing answers to.
    ["foo.invalid", "unreachable"],
    ["api.test", "unreachable"],
    ["widgets.example", "unreachable"],
    ["example.com", "unreachable"],
    ["www.example.org", "unreachable"],
    ["abcdefghijklmnop.onion", "unreachable"],
    // A reserved name outranks everything else it looks like.
    ["xn--80ak6aa92e.example", "unreachable"],
    // Punycode, whatever suffix it sits on.
    ["xn--80ak6aa92e.com", "lookalike"],
    ["api.xn--r8jz45g.jp", "lookalike"],
    // Addresses, public or not: a numeric last label is never a name.
    ["127.0.0.1", "ip_address"],
    ["10.0.0.5", "ip_address"],
    ["203.0.113.9", "ip_address"],
    // Names the workspace machine's own network resolves.
    ["localhost", "local_name"],
    ["app.localhost", "local_name"],
    ["gitlab", "local_name"],
    ["printer.local", "local_name"],
    ["vault.internal", "local_name"],
    ["nas.lan", "local_name"],
    ["mail.corp", "local_name"],
    ["router.home", "local_name"],
    ["hub.home.arpa", "local_name"],
    // A label that merely contains a reserved word is nothing special.
    ["localhost.acme-widgets.com", null],
    ["example.acme-widgets.com", null],
  ];

  it.each(cases)("reads %s as %s", (domain, expected) => {
    expect(domainWarning(domain)).toBe(expected);
  });
});

describe("the name a custom service is registered under", () => {
  it("is the scheme and the domain, with each dot written as an underscore", () => {
    expect(customServiceName("example.com", "https")).toBe("custom_https_example_com");
    expect(customServiceName("api.example.com", "http")).toBe("custom_http_api_example_com");
    expect(customServiceName("intranet.acme-widgets.com", "http")).toBe("custom_http_intranet_acme-widgets_com");
  });

  it("is a name of its own for each scheme and domain, near misses included", () => {
    const pairs: [string, string][] = [
      ["https", "a-b.com"],
      ["https", "a.b.com"],
      ["https", "a-b.c.com"],
      ["https", "a.b-c.com"],
      ["https", "ab.com"],
      ["https", "a.bc.om"],
      ["https", "example.com"],
      ["http", "example.com"],
      ["https", "example.co.m"],
      ["https", "xn--r8jz45g.com"],
      ["https", "x"],
      ["http", "s.x"],
      ["https", "10.0.0.5"],
    ];

    const names = pairs.map(([scheme, domain]) => customServiceName(domain, scheme));

    expect(new Set(names).size).toBe(names.length);
  });

  const domains = [
    "example.com",
    "a-b.com",
    "0example.com",
    "xn--r8jz45g.com",
    "a.b.c.example.com",
    "intranet",
    "10.0.0.5",
  ];
  const schemeAndDomainPairs = ["https", "http"].flatMap((scheme) => domains.map((domain) => ({ scheme, domain })));

  it.each(schemeAndDomainPairs)("is one latchkey admits for $scheme and $domain", ({ scheme, domain }) => {
    expect(customServiceName(domain, scheme)).toMatch(LATCHKEY_NAME_PATTERN);
  });
});

describe("the origin a custom service covers", () => {
  it("is the bare origin, for either scheme", () => {
    expect(baseApiUrlForDomain("api.example.com", "https")).toBe("https://api.example.com/");
    expect(baseApiUrlForDomain("api.example.com", "http")).toBe("http://api.example.com/");
  });
});
