<script lang="ts">
  // The name of a Wi-Fi network to join, chosen from a list of those in range,
  // strongest first. The box scans once when the picker appears and again only
  // when asked; "Other…" (or a failed scan) leaves the name to be typed, as for a
  // hidden network.
  import { untrack } from "svelte";
  import { scanNetworks } from "../lib/api";
  import { errorText } from "../lib/errors";
  import { i18n } from "../lib/i18n";
  import { radioKeydown } from "../lib/radiogroup";
  import type { WifiNetwork } from "../lib/types";
  import Icon from "./Icon.svelte";
  import type { IconName } from "./icons";
  import TextField from "./TextField.svelte";

  let {
    label,
    value = $bindable(""),
    open = $bindable(false),
  }: {
    // The list's heading.
    label: string;
    value?: string;
    // The chosen network has no password.
    open?: boolean;
  } = $props();

  const t = $derived(i18n.t);
  let networks = $state<WifiNetwork[] | null>(null);
  let failed = $state("");
  let other = $state(false);

  async function scan(): Promise<void> {
    networks = null;
    failed = "";
    try {
      networks = await scanNetworks();
    } catch (e) {
      failed = errorText(e, t);
      networks = [];
    }
    if (networks.length === 0) other = true;
  }

  $effect(() => untrack(() => void scan()));

  // A network chosen before a new scan stays, in range or not.
  const shown = $derived.by((): WifiNetwork[] => {
    const list = [...(networks ?? [])].sort((a, b) => b.signal - a.signal);
    if (other || !value || list.some((n) => n.ssid === value)) return list;
    return [...list, { ssid: value, signal: 0, secured: !open }];
  });

  function pick(network: WifiNetwork | null): void {
    other = network === null;
    value = network?.ssid ?? "";
    open = network?.secured === false;
  }

  function strength(signal: number): IconName {
    return signal >= 67 ? "wifi" : signal >= 34 ? "wifiMid" : "wifiLow";
  }

  const nothingChosen = $derived(!other && !shown.some((n) => n.ssid === value));
  const id = $props.id();
  let group = $state<HTMLDivElement>();
</script>

<div class="picker">
  <div class="head">
    <span class="label muted" id="{id}-label">{label}</span>
    <button type="button" class="rescan" disabled={networks === null} onclick={() => void scan()}>
      <span class:spinning={networks === null}><Icon name="restart" size={16} /></span>
      {t.wifi.rescan}
    </button>
  </div>
  {#if networks === null}
    <p class="caption muted" role="status">{t.wifi.scanning}</p>
  {:else if failed}
    <p class="caption muted">{t.wifi.scanFailed(failed)}</p>
  {:else if networks.length === 0}
    <p class="caption muted">{t.wifi.none}</p>
  {/if}
  <div
    class="list"
    role="radiogroup"
    tabindex="-1"
    aria-labelledby="{id}-label"
    bind:this={group}
    onkeydown={(event) => radioKeydown(event, group)}>
    {#each shown as network, i (network.ssid)}
      {@const checked = !other && network.ssid === value}
      <button
        type="button"
        class="option"
        role="radio"
        aria-checked={checked}
        tabindex={checked || (nothingChosen && i === 0) ? 0 : -1}
        onclick={() => pick(network)}>
        <span class="ssid">
          <span class="icon"><Icon name={strength(network.signal)} size={18} /></span>
          <span class="name">{network.ssid}</span>
          {#if network.signal > 0}<span class="visually-hidden">, {t.wifi.signal(network.signal)}</span>{/if}
        </span>
        {#if network.secured}
          <span class="icon" title={t.wifi.secured}>
            <Icon name="lock" size={16} /><span class="visually-hidden">, {t.wifi.secured}</span>
          </span>
        {:else}
          <span class="caption muted">{t.wifi.open}</span>
        {/if}
      </button>
    {/each}
    <button
      type="button"
      class="option"
      role="radio"
      aria-checked={other}
      tabindex={other || (nothingChosen && shown.length === 0) ? 0 : -1}
      onclick={() => pick(null)}>
      <span class="ssid">
        <span class="icon"><Icon name="edit" size={18} /></span>
        <span class="name">{t.wifi.other}</span>
      </span>
    </button>
  </div>
  {#if other}
    <TextField label={t.wifi.otherName} bind:value maxlength={32} autocomplete="off" />
  {/if}
</div>

<style>
  .picker {
    display: flex;
    flex-direction: column;
    gap: var(--space-2);
  }
  .head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: var(--space-2);
  }
  .rescan {
    display: inline-flex;
    align-items: center;
    gap: var(--space-1);
    min-height: 32px;
    padding: 0 var(--space-2);
    border: 0;
    border-radius: var(--radius);
    background: transparent;
    color: var(--accent);
    font-size: 13px;
    font-weight: 500;
    cursor: pointer;
  }
  .rescan:disabled {
    color: var(--muted);
    cursor: default;
  }
  .spinning {
    display: inline-flex;
    animation: spin 0.9s linear infinite;
  }
  .list {
    display: flex;
    flex-direction: column;
    gap: var(--space-1);
  }
  .option {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: var(--space-3);
    min-height: var(--touch);
    padding: var(--space-2) var(--space-3);
    border: 1px solid var(--line);
    border-radius: var(--radius);
    background: var(--raised);
    text-align: left;
    cursor: pointer;
  }
  .option[aria-checked="true"] {
    border-color: var(--accent);
    background: color-mix(in srgb, var(--accent) var(--tint), var(--raised));
  }
  .ssid {
    display: flex;
    align-items: center;
    gap: var(--space-3);
    min-width: 0;
  }
  .name {
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }
  .icon {
    display: inline-flex;
    flex-shrink: 0;
    color: var(--muted);
  }
  .option[aria-checked="true"] .icon {
    color: var(--accent);
  }
  @keyframes spin {
    to {
      transform: rotate(360deg);
    }
  }
</style>
