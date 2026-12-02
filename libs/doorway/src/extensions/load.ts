import type { Extension } from 'latchkey';

/**
 * The extension files are imported when a role asks for them and not when
 * this module is loaded: each reads its configuration from the environment as
 * it is imported, and two of them read data files that only the desktop role
 * has.
 */

/** The extensions of the gateway on the user's computer, in the order `latchkey gateway` loads their files. */
export async function loadDesktopExtensions(): Promise<readonly Extension[]> {
  const deviceList = await import('./device_list.mjs');
  const mindsApiProxy = await import('./minds_api_proxy.mjs');
  const permissionRequests = await import('./permission_requests.mjs');
  const permissions = await import('./permissions.mjs');
  return [
    { name: 'device_list', handler: deviceList.default },
    { name: 'minds_api_proxy', handler: mindsApiProxy.default },
    { name: 'permission_requests', handler: permissionRequests.default, stop: permissionRequests.stop },
    { name: 'permissions', handler: permissions.default },
  ];
}

/** The one extension of a machine's gateway, which forwards the desktop-owned routes to a desktop. */
export async function loadMachineExtensions(): Promise<readonly Extension[]> {
  const desktopGatewayProxy = await import('./desktop_gateway_proxy.mjs');
  return [{ name: 'desktop_gateway_proxy', handler: desktopGatewayProxy.default }];
}
