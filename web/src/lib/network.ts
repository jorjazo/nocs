// The box's Wi-Fi interfaces and their roles: at most one station (it joins the known
// networks) and one access point; the others are off. nocs-system applies them.
import type { NetworkRolesRequest, NetworkState, WifiInterface } from "./types";

export type Role = WifiInterface["role"];

// The interfaces as Rig lists them: the computer's own first, then USB adapters.
export function interfaces(network: NetworkState): [string, WifiInterface][] {
  return Object.entries(network.interfaces).sort(
    ([a, x], [b, y]) => Number(x.usb) - Number(y.usb) || a.localeCompare(b),
  );
}

// The roles with `name` given `role`. An interface taking the other's role swaps them
// (when the other can take its old one), so the box keeps a station; otherwise the
// interface that had the role is off.
export function withRole(
  network: Pick<NetworkState, "station" | "ap" | "interfaces">,
  name: string,
  role: Role,
): NetworkRolesRequest {
  const roles: NetworkRolesRequest = { station: network.station, ap: network.ap };
  const had = roles.station === name ? "station" : roles.ap === name ? "ap" : null;
  if (had === role) return roles;
  const other = role === "off" ? null : roles[role];
  if (had !== null) roles[had] = null;
  if (role !== "off") roles[role] = name;
  const swap = other === null ? undefined : network.interfaces[other];
  if (had !== null && other !== null && swap?.present && (had === "station" || swap.ap_capable)) roles[had] = other;
  return roles;
}

// Whether `name` may take `role`: not both roles none, a new role only plugged in, the
// access point only where the radio can be one.
export function canTake(network: NetworkState, name: string, role: Role): boolean {
  const iface = network.interfaces[name];
  if (!iface || iface.role === role) return true;
  const roles = withRole(network, name, role);
  if (roles.station === null && roles.ap === null) return false;
  if (role === "off") return true;
  return iface.present && (role !== "ap" || iface.ap_capable);
}

const present = (network: NetworkState, name: string | null): boolean =>
  name !== null && network.interfaces[name]?.present === true;

// An interface joins networks: none does when only the access point's is plugged in.
export function canJoin(network: NetworkState): boolean {
  return present(network, network.station) || !present(network, network.ap);
}

// The access point is on an interface of its own: a phone on it stays when the station
// joins a network.
export function apBeside(network: NetworkState): boolean {
  return present(network, network.station) && present(network, network.ap);
}

// What the box is on now: its access point's interface and its station's network.
export function onAir(network: NetworkState): { ap: boolean; ssid: string | null; station: boolean } {
  const all = Object.values(network.interfaces);
  const station = all.find((i) => i.mode === "station");
  return { ap: all.some((i) => i.mode === "ap"), station: station !== undefined, ssid: station?.ssid ?? null };
}
