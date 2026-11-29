import {
  buildCustomServiceRegistration,
  CustomServiceDomainError,
  CustomServiceError,
  customServiceName,
  DEFAULT_CREDENTIAL_HEADER,
  isCustomServiceName,
  listCustomServices,
  LOGIN_FLOWS,
  mcpParamsOf,
  registrationCredentialHeader,
  registrationLoginFlowName,
  validateCredentialHeader,
  validateDomain,
  validateLoginFlow,
  validateMcpLoginOnDomain,
  validateScheme,
  type CustomServiceLogin,
  type Scheme,
} from '../policy/customServices.js';
import { isJsonEqual, memberOf, type JsonObject, type JsonValue } from '../policy/json.js';
import {
  readRegisteredServices,
  removeServiceRegistration,
  writeServiceRegistration,
} from '../policy/latchkeyConfig.js';
import { describePublishedAuthorizationServers, verifyMcpLogin } from '../policy/mcpMetadata.js';
import { optionalObject, requireKnownMembers, requireNonEmptyText, requireText } from './body.js';
import { describeRegistration } from './catalog.js';
import { OperationRefusal } from './refusal.js';
import type { Operation, OperationCall } from './route.js';
import type { OperationRuntime } from './runtime.js';
import { readSnapshot } from './snapshot.js';
import type { ServicesRegisterAnswer, SnapshotAnswer } from './types.js';

interface RegistrationRequest {
  readonly domain: string;
  readonly scheme: Scheme;
  readonly login: CustomServiceLogin | null;
  readonly header: string | null;
}

function readLogin(body: JsonObject): CustomServiceLogin | null {
  const login = optionalObject(body, 'login');
  if (login === null) {
    return null;
  }
  requireKnownMembers(login, ['url', 'flow', 'flow_params']);
  const flowName = requireText(login, 'flow');
  const flow = LOGIN_FLOWS.find((candidate) => candidate === flowName);
  if (flow === undefined) {
    throw new OperationRefusal('BAD_REQUEST', `The login's flow must be one of ${LOGIN_FLOWS.join(', ')}.`);
  }
  const flowParams = optionalObject(login, 'flow_params');
  if (flowParams === null) {
    throw new OperationRefusal('BAD_REQUEST', `The login's flow_params are required for the ${flow} flow.`);
  }
  return { url: requireText(login, 'url'), flow, flowParams };
}

/**
 * Read what a request asks to be registered, held to the rules of what a
 * domain may be, where a sign-in's addresses may point, and what a header
 * may be.
 */
function readRegistrationRequest(body: JsonObject): RegistrationRequest {
  requireKnownMembers(body, ['domain', 'scheme', 'login', 'header']);
  const rawDomain = requireText(body, 'domain');
  const rawScheme = requireText(body, 'scheme');
  const login = readLogin(body);
  const rawHeader: JsonValue | undefined = memberOf(body, 'header');
  if (rawHeader !== undefined && rawHeader !== null && typeof rawHeader !== 'string') {
    throw new OperationRefusal('BAD_REQUEST', "The body's header must be a string.");
  }
  const header = rawHeader ?? null;
  if (login !== null && header !== null) {
    throw new OperationRefusal('BAD_REQUEST', 'A service is registered with a login or with a header, and not both.');
  }
  try {
    const domain = validateDomain(rawDomain);
    const scheme = validateScheme(rawScheme);
    if (login !== null) {
      validateLoginFlow(domain, scheme, login);
    }
    if (header !== null) {
      validateCredentialHeader(header, 'header');
    }
    return { domain, scheme, login, header };
  } catch (error) {
    if (error instanceof CustomServiceDomainError) {
      throw new OperationRefusal('INVALID_DOMAIN', error.message);
    }
    if (error instanceof CustomServiceError) {
      throw new OperationRefusal('BAD_REQUEST', error.message);
    }
    throw error;
  }
}

/**
 * Whether two registrations describe one service the same way. A service
 * with no sign-in that names no header sends the default one, so naming the
 * default is no other description.
 */
function isSameDescription(left: JsonObject, right: JsonObject): boolean {
  const comparable = (registration: JsonObject): JsonObject => ({
    baseApiUrl: memberOf(registration, 'baseApiUrl') ?? null,
    loginUrl: memberOf(registration, 'loginUrl') ?? null,
    loginFlow: memberOf(registration, 'loginFlow') ?? null,
    header:
      registrationLoginFlowName(registration) === null
        ? (registrationCredentialHeader(registration) ?? DEFAULT_CREDENTIAL_HEADER)
        : null,
  });
  return isJsonEqual(comparable(left), comparable(right));
}

/**
 * Refuse the sign-in of an MCP server unless something other than the
 * request vouches for its endpoints: the token endpoint receives the
 * authorization code, so a request must not get to name one of its own. The
 * endpoints are checked against what the server's origin publishes, and
 * held to the domain when it publishes nothing.
 */
async function requireTrustedMcpLogin(runtime: OperationRuntime, request: RegistrationRequest): Promise<void> {
  const login = request.login;
  if (login === null || login.flow !== 'mcp') {
    return;
  }
  const params = mcpParamsOf(login.flowParams);
  const verdict = await verifyMcpLogin(
    params.mcpEndpoint,
    login.url,
    params.tokenEndpoint,
    params.registrationEndpoint,
    runtime.host.fetchJson
  );
  const published = verdict.published.map((server) => ({
    issuer: server.issuer,
    authorization_endpoint: server.authorizationEndpoint,
    token_endpoint: server.tokenEndpoint,
    registration_endpoint: server.registrationEndpoint,
  }));
  if (verdict.kind === 'MISMATCH') {
    throw new OperationRefusal(
      'LOGIN_MISMATCH',
      `${params.mcpEndpoint} publishes other OAuth endpoints than the request names.`,
      describePublishedAuthorizationServers(verdict.published),
      { published }
    );
  }
  if (verdict.kind === 'UNPUBLISHED') {
    try {
      validateMcpLoginOnDomain(request.domain, login.url, params);
    } catch (error) {
      if (error instanceof CustomServiceError) {
        throw new OperationRefusal(
          'LOGIN_MISMATCH',
          `${params.mcpEndpoint} publishes no OAuth metadata to check the sign-in against, ` +
            `so its endpoints have to stay with ${request.domain}.`,
          error.message,
          { published }
        );
      }
      throw error;
    }
  }
}

/**
 * Answer a registration with the service the machine has for its origin:
 * the snapshot when it is described the same way, and a refusal when it is
 * described another way. Resolves to null when the machine has none.
 */
async function answerRegistered(
  runtime: OperationRuntime,
  call: OperationCall,
  serviceName: string,
  registration: JsonObject
): Promise<ServicesRegisterAnswer | null> {
  // A registration that cannot be read as a service is none the machine has: it is written over.
  const existing = listCustomServices(
    readRegisteredServices(runtime.host.latchkeyDirectory),
    new Set(),
    () => undefined
  ).find((service) => service.name === serviceName);
  if (existing === undefined) {
    return null;
  }
  if (!isSameDescription(existing.registration, registration)) {
    throw new OperationRefusal(
      'SERVICE_EXISTS',
      `This machine already has ${serviceName} registered, with another description.`,
      null,
      { service: serviceName, registration: describeRegistration(existing) }
    );
  }
  return { snapshot: await readSnapshot(runtime, call.policy), service: serviceName };
}

/**
 * Register a service, or answer the one the machine has. It takes its turns
 * itself, because what an MCP server publishes is read with no turn held:
 * the server is one an agent named, and it answers as slowly as it likes.
 * Such a registration takes a turn to find that the machine has no such
 * service, reads the server, and takes another to write, which looks again
 * so that two registrations cannot write over each other.
 */
async function register(runtime: OperationRuntime, call: OperationCall): Promise<ServicesRegisterAnswer> {
  const request = readRegistrationRequest(call.body);
  const { host, writes } = runtime;
  const serviceName = customServiceName(request.domain, request.scheme);
  const registration = buildCustomServiceRegistration(request.domain, request.scheme, request.login, request.header);
  if (request.login?.flow === 'mcp') {
    const registered = await writes.run(() => answerRegistered(runtime, call, serviceName, registration));
    if (registered !== null) {
      return registered;
    }
    await requireTrustedMcpLogin(runtime, request);
  }
  return writes.run(async () => {
    const registered = await answerRegistered(runtime, call, serviceName, registration);
    if (registered !== null) {
      return registered;
    }
    // The answer holds the snapshot, so a doorway that could not read one refuses before it changes anything.
    runtime.store.environment();
    writeServiceRegistration(host.latchkeyDirectory, serviceName, registration);
    return { snapshot: await readSnapshot(runtime, call.policy), service: serviceName };
  });
}

async function remove(runtime: OperationRuntime, call: OperationCall): Promise<SnapshotAnswer> {
  requireKnownMembers(call.body, ['service']);
  const serviceName = requireNonEmptyText(call.body, 'service');
  if (!isCustomServiceName(serviceName)) {
    throw new OperationRefusal('UNKNOWN_SERVICE', `${serviceName} is no service this machine registered itself.`);
  }
  const isAccountStored = (await runtime.store.listAccounts()).some((stored) => stored.service === serviceName);
  if (isAccountStored) {
    throw new OperationRefusal('SERVICE_IN_USE', `An account of ${serviceName} is stored on this machine.`);
  }
  // A service that is not registered was removed already, as by the first delivery of this request.
  removeServiceRegistration(runtime.host.latchkeyDirectory, serviceName);
  return { snapshot: await readSnapshot(runtime, call.policy) };
}

export function servicesOperations(runtime: OperationRuntime): readonly Operation[] {
  return [
    { name: 'services.register', method: 'POST', turn: 'OWN', handle: (call) => register(runtime, call) },
    { name: 'services.remove', method: 'POST', turn: 'WHOLE', handle: (call) => remove(runtime, call) },
  ];
}
