<script lang="ts">
  // Rig's network, where nocs-system runs it (the appliance, ADR 0028): the box's
  // name, what it is on, the networks it joins by itself and the role of each Wi-Fi
  // interface; renaming it, joining a network and the access point open as sheets.
  // Observers see only the name and where the box is. Where nocs-system renames the
  // box but does not run its network (a PC whose owner enabled it), the section has
  // only the name.
  import Banner from "../../components/Banner.svelte";
  import Button from "../../components/Button.svelte";
  import Chip from "../../components/Chip.svelte";
  import ConfirmButton from "../../components/ConfirmButton.svelte";
  import CopyButton from "../../components/CopyButton.svelte";
  import DeviceRow from "../../components/DeviceRow.svelte";
  import CountrySelect from "../../components/CountrySelect.svelte";
  import Section from "../../components/Section.svelte";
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
  import { networkAttention } from "../../lib/rigsections";
  import type { AccessPointRequest, WifiInterface } from "../../lib/types";

  const t = $derived(i18n.t);
  const network = $derived(live.app.network ?? null);
  const hostname = $derived(live.app.system?.hostname ?? "nocs");
  const canRename = $derived(auth.owner && (live.app.system?.operations.includes("hostname.set") ?? false));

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

  function setRole(name: string, role: Role): void {
    if (!network || network.interfaces[name]?.role === role) return;
    void act("roles", () => setNetworkRoles(withRole(network, name, role)));
  }

  function doing(iface: WifiInterface): string {
    if (!network) return "";
    if (!iface.present) return t.network.unplugged;
    if (iface.mode === "ap") return `${t.network.ap(network.ap_ssid)} · ${t.network.apClients(network.ap_clients)}`;
    if (iface.mode === "station") return iface.ssid ? t.network.station(iface.ssid) : t.network.stationHidden;
    return iface.role === "off" ? t.network.off : t.network.none;
  }
</script>

{#if network || canRename}
  <Section
    id="network"
    title={t.network.title}
    summary={network ? where : `${hostname}.local`}
    status={attention ? { tone: "warning", text: t.rig.attention[attention] } : null}>
    <div class="name">
      <span class="label muted">{t.network.name}</span>
      <div class="line">
        <span class="mono">{hostname}.local</span>
        <CopyButton text="http://{hostname}.local" />
        {#if canRename}<Button variant="text" onclick={openRename}>{t.network.renameOpen}</Button>{/if}
      </div>
    </div>

    {#if network}
      <p class="where">
        <span>{where}</span>
        {#if air?.ap}<span class="muted">· {t.network.apClients(network.ap_clients)}</span>{/if}
        {#if network.ethernet}<Chip tone="ok">{t.network.ethernet}</Chip>{/if}
      </p>
      {#if network.ap_default_password && auth.owner}
        <Banner icon="alert" tone="warning">{t.network.defaultPassword}</Banner>
      {/if}
      {#if network.joining}
        <p class="muted" role="status">{t.network.joining(network.joining)}</p>
      {:else if network.last_join && !network.last_join.ok}
        <p class="error">{t.network.joinFailed(network.last_join.ssid, network.last_join.error ?? "")}</p>
      {/if}

      {#if auth.owner}
        <h4 class="label muted subsection">{t.network.known}</h4>
        {#if network.known.length === 0}
          <p class="muted">{t.network.noKnown}</p>
        {:else}
          <ul class="rows">
            {#each network.known as name (name)}
              <DeviceRow icon="device" title={name}>
                {#snippet trailing()}
                  <ConfirmButton
                    label={t.network.forget}
                    confirmLabel={t.network.confirmForget}
                    busy={busy === `forget:${name}`}
                    onconfirm={() => act(`forget:${name}`, () => forgetNetwork(name))} />
                {/snippet}
              </DeviceRow>
            {/each}
          </ul>
        {/if}

        <div class="buttons">
          <Button onclick={() => openSheet("join")} disabled={!canJoin(network)}>{t.network.joinOpen}</Button>
          <Button onclick={() => openSheet("ap")}>{t.network.apOpen}</Button>
        </div>
        {#if !canJoin(network)}<p class="caption muted">{t.network.joinNoStation}</p>{/if}

        <h4 class="label muted subsection">{t.network.interfaces}</h4>
        <div>
          {#each listed as [name, iface] (name)}
            <div class="interface">
              <ul class="rows">
                <DeviceRow
                  icon={iface.usb ? "device" : "server"}
                  title={iface.usb ? t.network.usbAdapter : t.network.builtIn}
                  subtitle={`${name} · ${doing(iface)}`} />
              </ul>
              <SegmentedControl
                label={`${iface.usb ? t.network.usbAdapter : t.network.builtIn} ${name}`}
                options={roleOptions(name)}
                value={iface.role}
                disabled={busy === "roles"}
                onchange={(role) => setRole(name, role)} />
            </div>
          {/each}
        </div>
        <p class="caption muted">{t.network.rolesHint}</p>
      {/if}
    {/if}
    {#if auth.owner}
      {#if error && sheet === null}<p class="error">{error}</p>{/if}
      {#if note}<p class="muted" role="status">{note}</p>{/if}
    {/if}
  </Section>

  {#if sheet === "rename"}
    <Sheet title={t.network.rename} onclose={closeSheet}>
      <form class="form" onsubmit={rename}>
        <TextField
          label={t.network.name}
          hint={t.network.renameHint}
          bind:value={name}
          required
          maxlength={63} />
        {#if error}<p class="error">{error}</p>{/if}
        <div><Button variant="primary" type="submit" busy={busy === "rename"}>{t.network.save}</Button></div>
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
  .name {
    display: flex;
    flex-direction: column;
    gap: var(--space-1);
  }
  .line {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: var(--space-3);
    flex-wrap: wrap;
    font-size: 17px;
  }
  .where {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: var(--space-2);
    font-size: 17px;
  }
  .buttons {
    display: flex;
    flex-wrap: wrap;
    gap: var(--space-3);
  }
  .subsection {
    margin: var(--space-2) 0 0;
  }
  .rows {
    margin: 0;
    padding: 0;
    list-style: none;
  }
  .form {
    display: flex;
    flex-direction: column;
    gap: var(--space-3);
  }
  .interface {
    display: flex;
    flex-direction: column;
    gap: var(--space-2);
    padding-bottom: var(--space-3);
  }
  .error {
    color: var(--error);
    overflow-wrap: anywhere;
  }
</style>
