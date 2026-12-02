import { describe, expect, it } from 'vitest';

import { computeConnectorPermissions, PermissionNotGrantableError } from '../src/policy/connectorPermissions.js';
import { withImplicitPermissions, type ServiceScope } from '../src/policy/servicesCatalog.js';

function scopeOf(
  scope: string,
  permissionNames: readonly string[],
  implicitNames: readonly string[] = []
): ServiceScope {
  return {
    serviceName: scope,
    scope,
    displayName: scope,
    description: null,
    permissions: [
      ...implicitNames.map((name) => ({ name, description: null, isImplicit: true })),
      ...permissionNames.map((name) => ({ name, description: null, isImplicit: false })),
    ],
    scopeSchema: null,
  };
}

const SLACK = scopeOf('slack-api', ['slack-read-all', 'slack-write-all', 'slack-chat-read', 'slack-chat-write']);
const NOTION = scopeOf(
  'notion-mcp-api',
  ['notion-mcp-read-all', 'notion-mcp-write-all', 'notion-mcp-search'],
  ['notion-mcp-session']
);

describe('the permissions of one account once one of them was turned', () => {
  it('are the whole set, and not what changed', () => {
    const enabled = computeConnectorPermissions(SLACK, ['slack-read-all'], 'slack-chat-write', true);
    expect(enabled).toEqual(['slack-read-all', 'slack-chat-write']);

    expect(computeConnectorPermissions(SLACK, enabled, 'slack-read-all', false)).toEqual(['slack-chat-write']);
  });

  it('are in the catalog’s order, with a name the catalog does not know kept after them', () => {
    expect(
      computeConnectorPermissions(SLACK, ['hand-edited-extra', 'slack-chat-read'], 'slack-read-all', true)
    ).toEqual(['slack-read-all', 'slack-chat-read', 'hand-edited-extra']);
  });

  it('can be none at all, and can be the one that covers the whole scope', () => {
    expect(computeConnectorPermissions(SLACK, ['slack-read-all'], 'slack-read-all', false)).toEqual([]);
    expect(computeConnectorPermissions(SLACK, [], 'any', true)).toEqual(['any']);
  });

  it('never take a permission the catalog does not list under the scope', () => {
    expect(() => computeConnectorPermissions(SLACK, [], 'slack-users-read', true)).toThrow(PermissionNotGrantableError);
  });

  it('gain the scope’s handshake with whatever is chosen', () => {
    expect(computeConnectorPermissions(NOTION, [], 'notion-mcp-search', true)).toEqual([
      'notion-mcp-search',
      'notion-mcp-session',
    ]);
  });

  it('lose the handshake with the last chosen one', () => {
    expect(
      computeConnectorPermissions(NOTION, ['notion-mcp-search', 'notion-mcp-session'], 'notion-mcp-search', false)
    ).toEqual([]);
  });

  it('gain the handshake a rule from before it was implied lacks', () => {
    expect(computeConnectorPermissions(NOTION, ['notion-mcp-search'], 'notion-mcp-read-all', true)).toEqual([
      'notion-mcp-read-all',
      'notion-mcp-search',
      'notion-mcp-session',
    ]);
  });

  it('never have the handshake itself turned', () => {
    expect(() =>
      computeConnectorPermissions(NOTION, ['notion-mcp-search', 'notion-mcp-session'], 'notion-mcp-session', false)
    ).toThrow(PermissionNotGrantableError);
  });
});

describe('the permissions a grant writes', () => {
  it('are the chosen ones and then the implicit ones, each once, and none for no choice', () => {
    expect(withImplicitPermissions(NOTION, ['notion-mcp-search'])).toEqual(['notion-mcp-search', 'notion-mcp-session']);
    expect(withImplicitPermissions(NOTION, ['notion-mcp-session', 'notion-mcp-search'])).toEqual([
      'notion-mcp-session',
      'notion-mcp-search',
    ]);
    expect(withImplicitPermissions(NOTION, [])).toEqual([]);
    expect(withImplicitPermissions(SLACK, ['slack-read-all'])).toEqual(['slack-read-all']);
  });
});
