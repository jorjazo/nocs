<script lang="ts">
  // System → Network, where nocs-system runs it (the appliance, ADR 0028): the box's
  // name, what it is on, the role of each Wi-Fi interface, the networks it joins by
  // itself, and Tailscale. A change that may cut this device off (a role, the name)
  // asks first; renaming it, joining a network and the access point open as sheets.
  // Where nocs-system renames the box but does not run its network (a PC whose owner
  // enabled it), the card has only the name.
  import Banner from "../../components/Banner.svelte";
  import Button from "../../components/Button.svelte";
  import Card from "../../components/Card.svelte";
  import Chip from "../../components/Chip.svelte";
  import ConfirmButton from "../../components/ConfirmButton.svelte";
  import CopyButton from "../../components/CopyButton.svelte";
  import CountrySelect from "../../components/CountrySelect.svelte";
  import SegmentedControl from "../../components/SegmentedControl.svelte";
  import Sheet from "../../components/Sheet.svelte";
  import TextField from "../../components/TextField.svelte";
  import WifiPicker from "../../components/WifiPicker.svelte";
  import { forgetNetwork, joinNetwork, setAccessPoint, setHostname, setNetworkRoles } from "../../lib/api";
  import { auth } from "../../lib/auth.svelte";
  import { hostName } from "../../lib/boxsetup";
  import { isCountry } from "../../lib/countries";
  import { errorText } from "../../lib/errors";
  import { i18n } from "../../lib/i18n";
  import { live } from "../../lib/live.svelte";
  import { apBeside, canJoin, canTake, interfaces, onAir, withRole, type Role } from "../../lib/network";
  import { networkAttention } from "../../lib/sections";
  import Tailscale from "./Tailscale.svelte";
  import type { AccessPointRequest, WifiInterface } from "../../lib/types";

  const t = $derived(i18n.t);
  const network = $derived(live.app.network ?? null);
  const hostname = $derived(live.app.system?.hostname ?? "nocs");
  const canRename = $derived(auth.owner && (live.app.system?.operations.includes("hostname.set") ?? false));
  // Tailscale runs without nocs-system (a PC): the card shows for it alone too.
  const tailnet = $derived(auth.owner && !!live.app.tailscale);

  const air = $derived(network ? onAir(network) : null);
  const where = $derived.by(() => {
    if (!network || !air) return "";
    const parts: string[] = [];
    if (air.ap) parts.push(t.network.ap(network.ap_ssid));
    // Observers do not get network names (ADR 0047).
    if (air.station) parts.push(air.ssid ? t.network.station(air.ssid) : t.network.stationHidden);
    return parts.length ? parts.join(" · ") : t.network.none;
  });
  const beside = $derived(network ? apBeside(network) : false);

  const attention = $derived(networkAttention(network, auth.owner));
  type SheetName = "rename" | "join" | "ap";
  let sheet = $state<SheetName | null>(null);

  function openSheet(which: SheetName): void {
    error = "";
    note = "";
    sheet = which;
  }

  // An error in a sheet belongs to it: closed, it does not reappear in the section.
  function closeSheet(): void {
    error = "";
    sheet = null;
  }

  let busy = $state<string | null>(null);
  let error = $state("");
  let note = $state("");

  async function act(key: string, run: () => Promise<void>, done?: string): Promise<boolean> {
    busy = key;
    error = "";
    note = "";
    try {
      await run();
      if (done) note = done;
      return true;
    } catch (e) {
      error = errorText(e, t);
      return false;
    } finally {
      busy = null;
    }
  }

  // -- The box's name -------------------------------------------------------------

  let name = $state("");

  function openRename(): void {
    name = hostname;
    openSheet("rename");
  }

  async function rename(event: SubmitEvent): Promise<void> {
    event.preventDefault();
    const wanted = hostName(name);
    if (wanted === null) {
      error = t.network.nameInvalid;
      return;
    }
    if (wanted === hostname) {
      sheet = null;
      return;
    }
    if (await act("rename", () => setHostname(wanted), t.network.renamed(wanted))) sheet = null;
  }

  // -- Joining a network ----------------------------------------------------------

  let ssid = $state("");
  let password = $state("");
  let openNetwork = $state(false);

  async function join(event: SubmitEvent): Promise<void> {
    event.preventDefault();
    const name = ssid.trim();
    const started = beside ? t.network.joinStartedBeside(name) : t.network.joinStarted(name);
    if (await act("join", () => joinNetwork(name, openNetwork ? null : password || null), started)) {
      password = "";
      sheet = null;
    }
  }

  // -- Access point ---------------------------------------------------------------

  let apName = $state("");
  let apPassword = $state("");
  let country = $state("");
  // Fill the form from the box, once it is known: a field cleared by hand stays empty.
  let filled = false;
  $effect(() => {
    if (!network || filled) return;
    filled = true;
    apName = network.ap_ssid;
    if (network.country !== "00") country = network.country;
  });

  async function saveAccessPoint(event: SubmitEvent): Promise<void> {
    event.preventDefault();
    if (!network) return;
    const body: AccessPointRequest = {};
    if (apName.trim() && apName.trim() !== network.ap_ssid) body.ssid = apName.trim();
    if (apPassword) body.password = apPassword;
    if (isCountry(country) && country !== network.country) body.country = country;
    if (Object.keys(body).length === 0) {
      sheet = null;
      return;
    }
    if (await act("ap", () => setAccessPoint(body), t.network.saved)) {
      apPassword = "";
      sheet = null;
    }
  }

  // -- Interfaces -----------------------------------------------------------------

  const listed = $derived(network ? interfaces(network) : []);

  function roleOptions(name: string): { value: Role; label: string; disabled: boolean }[] {
    return (["station", "ap", "off"] as const).map((value) => ({
      value,
      label: t.network.roles[value],
      disabled: !network || !canTake(network, name, value),
    }));
  }

  // A role asks first: this device may be on the very interface that changes.
  let pending = $state<{ name: string; role: Role } | null>(null);

  function setRole(name: string, role: Role): void {
    if (!network || network.interfaces[name]?.role === role) return;
    pending = { name, role };
  }

  function confirmRole(): void {
    const change = pending;
    pending = null;
    if (!network || !change) return;
    void act("roles", () => setNetworkRoles(withRole(network, change.name, change.role)));
  }

  function doing(iface: WifiInterface): string {
    if (!network) return "";
    if (!iface.present) return t.network.unplugged;
    if (iface.mode === "ap") return `${t.network.ap(network.ap_ssid)} · ${t.network.apClients(network.ap_clients)}`;
    if (iface.mode === "station") return iface.ssid ? t.network.station(iface.ssid) : t.network.stationHidden;
    return iface.role === "off" ? t.network.off : t.network.none;
  }
</script>

{#if network || canRename || tailnet}
  <Card
    id="network"
    wide
    title={t.network.title}
    subtitle={network ? where : null}
    status={attention ? { tone: "warning", text: t.rig.attention[attention] } : null}>
    {#snippet actions()}
      <span class="hostname mono">{hostname}.local</span>
      <CopyButton text="http://{hostname}.local" />
      {#if canRename}<Button small onclick={openRename}>{t.boxView.change}</Button>{/if}
    {/snippet}

    {#if network}
      {#if network.ap_default_password && auth.owner}
        <Banner icon="alert" tone="warning">{t.network.defaultPassword}</Banner>
      {/if}
      {#if pending}
        {@const iface = network.interfaces[pending.name]}
        <div class="confirm" role="alert">
          <p>
            {t.boxView.roleChange(
              `${iface?.usb ? t.network.usbAdapter : t.network.builtIn} (${pending.name})`,
              t.network.roles[pending.role],
            )}
            {t.boxView.mayLose(`http://${hostname}.local`)}
          </p>
          <div class="confirm-buttons">
            <Button small onclick={() => (pending = null)}>{t.boxView.cancel}</Button>
            <Button small variant="primary" onclick={confirmRole}>{t.boxView.confirmChange}</Button>
          </div>
        </div>
      {/if}

      <div class="columns">
        {#if auth.owner}
          <div class="column">
            <div class="column-head">
              <h3 class="label">{t.network.interfaces}</h3>
              <span class="caption muted">{t.boxView.rolesLimit}</span>
            </div>
            {#each listed as [name, iface] (name)}
              <div class="interface">
                <div class="interface-text">
                  <span class="strong">{iface.usb ? t.network.usbAdapter : t.network.builtIn} ({name})</span>
                  <span class="mono caption muted">{doing(iface)}</span>
                </div>
                <SegmentedControl
                  label={`${iface.usb ? t.network.usbAdapter : t.network.builtIn} ${name}`}
                  options={roleOptions(name)}
                  value={pending?.name === name ? pending.role : iface.role}
                  disabled={busy === "roles"}
                  onchange={(role) => setRole(name, role)} />
              </div>
            {/each}
            {#if network.ethernet}
              <div class="interface">
                <div class="interface-text"><span class="strong">{t.network.ethernet}</span></div>
                <Chip tone="ok">{t.boxView.linkUp}</Chip>
              </div>
            {/if}
            <p class="caption muted">{t.network.rolesHint}</p>
          </div>

          <div class="column">
            <div class="column-head">
              <h3 class="label">{t.network.known}</h3>
              <Button small variant="text" onclick={() => openSheet("join")} disabled={!canJoin(network)}>
                + {t.boxView.addNetwork}
              </Button>
            </div>
            {#if network.joining}
              <div class="known joining">
                <span>{network.joining}</span>
                <Chip tone="info">{t.boxView.connecting}</Chip>
              </div>
            {/if}
            {#if network.known.length === 0}
              <p class="muted">{t.network.noKnown}</p>
            {:else}
              <ul class="known-list">
                {#each network.known as name (name)}
                  <li class="known" class:current={air?.ssid === name}>
                    <span class="known-name">{name}</span>
                    {#if air?.ssid === name}
                      <Chip tone="ok">{t.boxView.connectedNet}</Chip>
                    {:else}
                      <ConfirmButton
                        small
                        label={t.network.forget}
                        confirmLabel={t.network.confirmForget}
                        busy={busy === `forget:${name}`}
                        onconfirm={() => act(`forget:${name}`, () => forgetNetwork(name))} />
                    {/if}
                  </li>
                {/each}
              </ul>
            {/if}
            {#if !canJoin(network)}<p class="caption muted">{t.network.joinNoStation}</p>{/if}
            {#if network.last_join && !network.last_join.ok && !network.joining}
              <p class="error">{t.network.joinFailed(network.last_join.ssid, network.last_join.error ?? "")}</p>
            {/if}
            <div><Button small onclick={() => openSheet("ap")}>{t.network.apOpen}</Button></div>
            <Tailscale />
          </div>
        {:else}
          <p>{where}</p>
        {/if}
      </div>
    {:else}
      <Tailscale />
    {/if}
    {#if auth.owner}
      {#if error && sheet === null}<p class="error">{error}</p>{/if}
      {#if note}<p class="muted" role="status">{note}</p>{/if}
    {/if}
  </Card>

  {#if sheet === "rename"}
    <Sheet title={t.network.rename} onclose={closeSheet}>
      <form class="form" onsubmit={rename}>
        <TextField
          label={t.network.name}
          hint={t.network.renameHint}
          bind:value={name}
          required
          maxlength={63} />
        <Banner icon="alert" tone="warning">{t.boxView.mayLose(`http://${hostName(name) ?? hostname}.local`)}</Banner>
        {#if error}<p class="error">{error}</p>{/if}
        <div><Button variant="primary" type="submit" busy={busy === "rename"}>{t.boxView.confirmChange}</Button></div>
      </form>
    </Sheet>
  {:else if sheet === "join"}
    <Sheet title={t.network.join} onclose={closeSheet}>
      <form class="form" onsubmit={join}>
        <WifiPicker label={t.network.ssid} bind:value={ssid} bind:open={openNetwork} />
        {#if !openNetwork}
          <TextField
            label={t.network.password}
            hint={t.network.passwordHint}
            type="password"
            autocomplete="off"
            bind:value={password}
            maxlength={63} />
        {/if}
        {#if ssid.trim()}
          <p class="caption muted">
            {beside ? t.network.joinHintBeside(ssid.trim()) : t.network.joinHint(ssid.trim(), hostname)}
          </p>
        {/if}
        {#if error}<p class="error">{error}</p>{/if}
        <div><Button variant="primary" type="submit" busy={busy === "join"} disabled={!ssid.trim()}>{t.network.joinButton}</Button></div>
      </form>
    </Sheet>
  {:else if sheet === "ap"}
    <Sheet title={t.network.accessPoint} onclose={closeSheet}>
      <form class="form" onsubmit={saveAccessPoint}>
        <TextField label={t.network.apName} bind:value={apName} maxlength={32} />
        <TextField
          label={t.network.apPassword}
          hint={t.network.apPasswordHint}
          type="password"
          autocomplete="new-password"
          bind:value={apPassword}
          minlength={8}
          maxlength={63} />
        <CountrySelect label={t.network.country} hint={t.network.countryHint} bind:value={country} />
        {#if error}<p class="error">{error}</p>{/if}
        <div><Button variant="primary" type="submit" busy={busy === "ap"}>{t.network.save}</Button></div>
      </form>
    </Sheet>
  {/if}
{/if}

<style>
  .hostname {
    padding: 0 var(--space-2);
    font-size: 13px;
  }
  .confirm {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: var(--space-2) var(--space-3);
    padding: var(--space-3);
    border-radius: var(--radius-md);
    background: var(--warning-container);
    color: var(--on-warning-container);
  }
  .confirm p {
    flex: 1 1 16rem;
  }
  .confirm-buttons {
    display: flex;
    gap: var(--space-2);
  }
  .columns {
    display: grid;
    grid-template-columns: minmax(0, 1fr);
    gap: var(--space-6);
  }
  .column {
    display: flex;
    flex-direction: column;
    gap: var(--space-2);
    min-width: 0;
  }
  .column-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: var(--space-2);
    min-height: 30px;
  }
  h3 {
    margin: 0;
  }
  .interface {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: var(--space-2) var(--space-3);
    padding: var(--space-3);
    border: 1px solid var(--line);
    border-radius: var(--radius-md);
    background: var(--raised);
  }
  .interface-text {
    display: flex;
    flex-direction: column;
    gap: 2px;
    min-width: 0;
  }
  .strong {
    font-weight: 600;
  }
  .known-list {
    display: flex;
    flex-direction: column;
    gap: var(--space-2);
    margin: 0;
    padding: 0;
    list-style: none;
  }
  .known {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: var(--space-2);
    min-height: 44px;
    padding: var(--space-1) var(--space-3);
    border: 1px solid var(--line);
    border-radius: var(--radius-md);
  }
  .known.current,
  .known.joining {
    background: var(--raised);
  }
  .known-name {
    min-width: 0;
    overflow-wrap: anywhere;
  }
  .current .known-name {
    font-weight: 600;
  }
  .form {
    display: flex;
    flex-direction: column;
    gap: var(--space-3);
  }
  .error {
    color: var(--error);
    overflow-wrap: anywhere;
  }
  @media (min-width: 1000px) {
    .columns {
      grid-template-columns: repeat(2, minmax(0, 1fr));
    }
  }
</style>
