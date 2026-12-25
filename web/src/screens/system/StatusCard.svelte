<script lang="ts">
  // System → Status: the box's health for everyone (the CPU, its memory and
  // temperature first); for the owner, restart, shut down and the diagnostics bundle
  // (ADR 0027). The box's name is under Network; the restarts of INDI and PHD2 are
  // on Profiles.
  import Banner from "../../components/Banner.svelte";
  import Card from "../../components/Card.svelte";
  import ConfirmButton from "../../components/ConfirmButton.svelte";
  import Icon from "../../components/Icon.svelte";
  import { ApiError, DIAGNOSTICS_URL, powerOff, reboot } from "../../lib/api";
  import { auth } from "../../lib/auth.svelte";
  import { errorText } from "../../lib/errors";
  import { formatBytes, formatDecimal, formatPlain, formatTemperature, formatTime } from "../../lib/format";
  import { i18n } from "../../lib/i18n";
  import { live } from "../../lib/live.svelte";
  import { systemAttention } from "../../lib/sections";

  const t = $derived(i18n.t);
  const locale = $derived(i18n.locale);

  const system = $derived(live.app.system ?? null);
  const health = $derived(system?.health ?? null);
  const timeSource = $derived(live.app.clock?.source ?? null);
  // Only where gpsd runs (the appliance, ADR 0029).
  const gps = $derived(live.app.gps?.connected ? live.app.gps : null);
  const gpsPosition = $derived.by(() => {
    if (!gps || gps.latitude === null || gps.longitude === null) return null;
    const parts = [`${formatDecimal(gps.latitude, locale, 4)}°`, `${formatDecimal(gps.longitude, locale, 4)}°`];
    if (gps.elevation !== null) parts.push(t.system.gpsElevation(formatPlain(gps.elevation, locale)));
    return parts.join(" · ");
  });
  const can = (op: string) => auth.owner && (system?.operations.includes(op) ?? false);

  // The three that move, as tiles.
  const tiles = $derived.by(() => {
    if (!health) return [];
    const items: { key: string; label: string; value: string }[] = [];
    if (health.cpu_used !== null) items.push({ key: "cpu", label: t.boxView.cpu, value: `${health.cpu_used} %` });
    if (health.memory_used !== null) {
      items.push({ key: "memory", label: t.system.memory, value: `${health.memory_used} %` });
    }
    if (health.cpu_temperature !== null) {
      items.push({ key: "temperature", label: t.boxView.temperature, value: formatTemperature(health.cpu_temperature, locale, 0) });
    }
    return items;
  });

  const readouts = $derived.by(() => {
    if (!health) return [];
    const items: { label: string; value: string; low?: boolean }[] = [];
    if (health.fan !== null) items.push({ label: t.system.fan, value: t.system.rpm(formatPlain(health.fan, locale)) });
    if (health.disk_free !== null) {
      items.push({ label: t.system.disk, value: t.system.free(formatBytes(health.disk_free, locale)) });
    }
    if (timeSource) items.push({ label: t.system.time, value: t.system.timeSource[timeSource] });
    // Observers get the fix without the position (ADR 0047).
    if (gps) {
      const value = gpsPosition ?? (gps.fix === "none" ? t.system.gpsNoFix : t.system.gpsFix(gps.fix.toUpperCase()));
      items.push({ label: t.system.gps, value });
    }
    if (health.under_voltage !== null) {
      const low = health.under_voltage;
      items.push({ label: t.system.supply, value: low ? t.system.supplyLow : t.system.supplyOk, low });
    }
    return items;
  });

  const attention = $derived(systemAttention(system));

  // -- Actions --------------------------------------------------------------------

  type Action = "restart" | "shutDown";
  let busy = $state<Action | null>(null);
  let error = $state("");
  // A restart or shut down refused because something runs: offer to force it.
  let refused = $state<Action | null>(null);
  let done = $state<"restarting" | "shuttingDown" | null>(null);

  async function act(action: Action, run: () => Promise<void>): Promise<boolean> {
    busy = action;
    error = "";
    refused = null;
    done = null;
    try {
      await run();
      return true;
    } catch (e) {
      error = errorText(e, t);
      if (e instanceof ApiError && e.status === 409) refused = action;
      return false;
    } finally {
      busy = null;
    }
  }

  async function restart(force = false): Promise<void> {
    if (await act("restart", () => reboot(force))) done = "restarting";
  }

  async function shutDown(force = false): Promise<void> {
    if (await act("shutDown", () => powerOff(force))) done = "shuttingDown";
  }
</script>

{#if system}
  <Card
    id="status"
    title={t.system.title}
    subtitle="{system.hostname}.local"
    status={attention
      ? { tone: attention === "problem" ? "error" : "warning", text: t.rig.attention[attention] }
      : health
        ? { tone: "ok", text: t.header.health.ok }
        : null}>
    {#each health?.warnings ?? [] as warning (warning)}
      <Banner icon="alert" tone={warning === "under_voltage" ? "error" : "warning"}>{t.system.warnings[warning]}</Banner>
    {/each}
    {#if health?.under_voltage === false && health.under_voltage_seen}
      <p class="muted">{t.system.underVoltageSeen(formatTime(health.under_voltage_seen, locale))}</p>
    {/if}

    {#if tiles.length > 0}
      <dl class="tiles">
        {#each tiles as item (item.key)}
          <div class="tile">
            <dt class="caption muted">{item.label}</dt>
            <dd class="mono">{item.value}</dd>
          </div>
        {/each}
      </dl>
    {/if}
    {#if readouts.length > 0}
      <dl class="readouts">
        {#each readouts as item, i (i)}
          <div class="readout-item">
            <dt class="caption muted">{item.label}</dt>
            <dd class="mono" class:low={item.low}>{item.value}</dd>
          </div>
        {/each}
      </dl>
    {/if}

    {#if auth.owner}
      <div class="diagnostics">
        <div>
          <p class="strong">{t.boxView.diagnostics}</p>
          <p class="caption muted">{t.system.diagnosticsHint}</p>
        </div>
        <a class="download" href={DIAGNOSTICS_URL} download><Icon name="download" size={18} />{t.system.diagnostics}</a>
      </div>

      {#if can("power.reboot") || can("power.poweroff")}
        <div class="power">
          {#if refused === "restart"}
            <ConfirmButton small label={t.system.restartAnyway} confirmLabel={t.system.confirmRestart} onconfirm={() => restart(true)} />
          {:else if can("power.reboot")}
            <ConfirmButton
              small
              label={t.system.restart}
              confirmLabel={t.system.confirmRestart}
              busy={busy === "restart"}
              onconfirm={() => restart()} />
          {/if}
          {#if refused === "shutDown"}
            <ConfirmButton small label={t.system.shutDownAnyway} confirmLabel={t.system.confirmShutDown} onconfirm={() => shutDown(true)} />
          {:else if can("power.poweroff")}
            <ConfirmButton
              small
              label={t.system.shutDown}
              confirmLabel={t.system.confirmShutDown}
              busy={busy === "shutDown"}
              onconfirm={() => shutDown()} />
          {/if}
        </div>
      {:else}
        <p class="caption muted">{t.system.noPower}</p>
      {/if}
      {#if error}<p class="error">{error}</p>{/if}
      {#if done}<p class="muted" role="status">{t.system[done]}</p>{/if}
    {/if}
  </Card>
{/if}

<style>
  .tiles {
    display: grid;
    grid-template-columns: repeat(3, minmax(0, 1fr));
    gap: var(--space-2);
    margin: 0;
  }
  .tile {
    display: flex;
    flex-direction: column;
    gap: 2px;
    padding: var(--space-3);
    border: 1px solid var(--line);
    border-radius: var(--radius-md);
    background: var(--raised);
  }
  .tile dd {
    margin: 0;
    font-size: 15px;
    font-weight: 600;
  }
  .readouts {
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(140px, 1fr));
    gap: var(--space-2) var(--space-4);
    margin: 0;
  }
  .readout-item {
    display: flex;
    flex-direction: column;
    gap: 2px;
  }
  dd {
    margin: 0;
  }
  .low {
    color: var(--error);
  }
  .diagnostics {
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
  .strong {
    font-weight: 600;
  }
  .download {
    display: inline-flex;
    align-items: center;
    gap: var(--space-1);
    min-height: 30px;
    padding: 0 var(--space-3);
    border: 1px solid var(--line);
    border-radius: var(--radius);
    color: var(--text);
    font-size: 13px;
    font-weight: 500;
    text-decoration: none;
  }
  .power {
    display: flex;
    flex-wrap: wrap;
    justify-content: flex-end;
    gap: var(--space-2);
    padding-top: var(--space-3);
    border-top: 1px solid var(--line);
  }
  .error {
    color: var(--error);
    overflow-wrap: anywhere;
  }
</style>
