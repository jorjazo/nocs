<script lang="ts">
  // The slew pad: the mount moves only while an arrow is held (two at once move
  // diagonally) and stops when it is let go, the page goes to the background or
  // the link drops; the server enforces it too (ADR 0015). Arrow keys work on a
  // keyboard (with `focused`, only while the pad has the focus: elsewhere they scroll the
  // page). Shown in the mount's sheet and in Explore's go to, where it is
  // compact and narrow: smaller arrows, the speed under them.
  import { untrack } from "svelte";
  import Button from "../../components/Button.svelte";
  import Icon from "../../components/Icon.svelte";
  import SegmentedControl from "../../components/SegmentedControl.svelte";
  import type { IconName } from "../../components/icons";
  import { i18n } from "../../lib/i18n";
  import { type Direction, PadLink } from "../../lib/mount.svelte";
  import type { MountState } from "../../lib/types";

  let {
    mount,
    disabled = false,
    reason = null,
    compact = false,
    narrow = false,
    focused = false,
    onhide,
  }: {
    mount: MountState;
    disabled?: boolean;
    // Why it is disabled, when that is not obvious.
    reason?: string | null;
    compact?: boolean;
    // In a narrow card (Explore's go to): the speed under smaller arrows.
    narrow?: boolean;
    focused?: boolean;
    // Folds the pad away, offered beside the speed.
    onhide?: () => void;
  } = $props();

  const t = $derived(i18n.t);
  const link = new PadLink();
  let rate = $state<string | null>(untrack(() => mount.slew_rate));
  // Drivers name their rates by index ("10x") and label them with the speed
  // ("1440x" on the AM5): people pick by the label.
  const rates = $derived(
    mount.slew_rates.map((value, index) => ({ value, label: mount.slew_rate_labels[index] ?? value })),
  );
  const index = $derived(rates.findIndex((option) => option.value === rate));
  const rateLabel = $derived(rates[index]?.label ?? rate ?? "");
  // Ten rates do not fit a segmented control on a phone: step through them.
  const stepped = $derived(compact || rates.length > 4);
  function step(by: number): void {
    const next = rates[index + by];
    if (next) rate = next.value;
  }

  // The link is open while the pad may be used.
  $effect(() => {
    if (disabled) return;
    link.open();
    return () => link.close();
  });
  $effect(() => {
    link.setRate(rate);
  });
  // Anything that takes the user's hand away lets go of the arrows.
  $effect(() => {
    const away = () => link.releaseAll();
    const hidden = () => {
      if (document.visibilityState !== "visible") away();
    };
    window.addEventListener("blur", away);
    document.addEventListener("visibilitychange", hidden);
    return () => {
      window.removeEventListener("blur", away);
      document.removeEventListener("visibilitychange", hidden);
    };
  });

  const KEYS: Record<string, Direction> = {
    ArrowUp: "north",
    ArrowDown: "south",
    ArrowLeft: "east",
    ArrowRight: "west",
  };

  let pad = $state<HTMLElement>();

  function typing(target: EventTarget | null): boolean {
    return target instanceof HTMLElement && (target.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(target.tagName));
  }

  function keydown(event: KeyboardEvent): void {
    const direction = KEYS[event.key];
    if (!direction || disabled || typing(event.target)) return;
    if (focused && !pad?.contains(event.target as Node)) return;
    event.preventDefault();
    if (!event.repeat) link.press(direction);
  }

  function keyup(event: KeyboardEvent): void {
    const direction = KEYS[event.key];
    if (direction) link.release(direction);
  }

  function down(event: PointerEvent, direction: Direction): void {
    if (disabled) return;
    event.preventDefault();
    link.press(direction);
    // Keeps the release with this button when the finger slides off it.
    try {
      (event.currentTarget as HTMLElement).setPointerCapture(event.pointerId);
    } catch {
      // A pointer the browser no longer tracks: its release still comes.
    }
  }

  const buttons: { direction: Direction; icon: IconName }[] = [
    { direction: "north", icon: "up" },
    { direction: "east", icon: "left" },
    { direction: "west", icon: "right" },
    { direction: "south", icon: "down" },
  ];

  const status = $derived(link.status);
  const message = $derived.by((): string | null => {
    if (reason) return reason;
    if (status?.latched) return t.mount.padLatched;
    if (!disabled && !link.connected) return t.mount.padOffline;
    if (mount.moved_by && link.held.length === 0) return t.mount.movedBy(mount.moved_by);
    return null;
  });
</script>

<svelte:window onkeydown={keydown} onkeyup={keyup} />

<div class="pad" class:compact class:narrow bind:this={pad}>
  <div class="cross" role="group" aria-label={t.mount.pad}>
    {#each buttons as { direction, icon } (direction)}
      <button
        type="button"
        class="arrow {direction}"
        class:held={link.held.includes(direction)}
        aria-label={t.mount[direction]}
        aria-pressed={link.held.includes(direction)}
        {disabled}
        onpointerdown={(event) => down(event, direction)}
        onpointerup={() => link.release(direction)}
        onpointercancel={() => link.release(direction)}
        onlostpointercapture={() => link.release(direction)}
        onkeydown={(event) => {
          if ((event.key === " " || event.key === "Enter") && !event.repeat && !disabled) {
            event.preventDefault();
            link.press(direction);
          }
        }}
        onkeyup={(event) => {
          if (event.key === " " || event.key === "Enter") link.release(direction);
        }}
        oncontextmenu={(event) => event.preventDefault()}>
        <Icon name={icon} size={28} />
        <span class="letter">{t.mount.letters[direction]}</span>
      </button>
    {/each}
    <span class="center mono" aria-hidden="true">{rateLabel}</span>
  </div>
  {#if rates.length > 1 && rate !== null}
    {#if stepped}
      <div class="rate" role="group" aria-label={t.mount.rate}>
        <span class="label muted">{t.mount.rate}</span>
        <div class="steps">
          <button
            type="button"
            class="step"
            aria-label={t.mount.slower}
            disabled={disabled || index <= 0}
            onclick={() => step(-1)}>
            <Icon name="minus" />
          </button>
          <span class="value mono" aria-live="polite">{rateLabel}</span>
          <button
            type="button"
            class="step"
            aria-label={t.mount.faster}
            disabled={disabled || index >= rates.length - 1}
            onclick={() => step(1)}>
            <Icon name="plus" />
          </button>
        </div>
        {#if onhide}<Button variant="text" onclick={onhide}>{t.mount.hidePad}</Button>{/if}
      </div>
    {:else}
      <SegmentedControl label={t.mount.rate} options={rates} value={rate} {disabled} onchange={(value) => (rate = value)} />
    {/if}
  {/if}
  <p class="caption" class:warning={status?.latched && !reason} class:muted={!status?.latched || reason} role="status">
    {message ?? t.mount.padHint}
  </p>
</div>

<style>
  .pad {
    display: flex;
    flex-direction: column;
    align-items: stretch;
    gap: var(--space-3);
  }
  /* Arrows on the left, speed on the right, the caption under both. */
  .compact {
    display: grid;
    grid-template-columns: auto minmax(0, 1fr);
    align-items: center;
    column-gap: var(--space-4);
    row-gap: var(--space-2);
  }
  .compact .cross {
    grid-template-columns: repeat(3, 56px);
    grid-template-rows: repeat(3, 56px);
  }
  .compact p {
    grid-column: 1 / -1;
  }
  .narrow {
    grid-template-columns: minmax(0, 1fr);
    justify-items: center;
  }
  .narrow .cross {
    grid-template-columns: repeat(3, 48px);
    grid-template-rows: repeat(3, 48px);
  }
  .narrow .rate {
    flex-direction: row;
    gap: var(--space-2);
  }
  .rate {
    display: flex;
    flex-direction: column;
    align-items: center;
    gap: var(--space-1);
  }
  .steps {
    display: flex;
    align-items: center;
    gap: var(--space-2);
  }
  .rate .value {
    min-width: 5ch;
    font-size: 17px;
    font-weight: 600;
    text-align: center;
  }
  .step {
    display: grid;
    place-items: center;
    width: var(--touch);
    height: var(--touch);
    border: 1px solid var(--line);
    background: var(--raised);
    color: var(--text);
    cursor: pointer;
  }
  .step:disabled {
    cursor: default;
    opacity: 0.45;
  }
  .cross {
    display: grid;
    grid-template-columns: repeat(3, 72px);
    grid-template-rows: repeat(3, 72px);
    gap: var(--space-2);
    justify-content: center;
  }
  .arrow {
    display: flex;
    flex-direction: column;
    align-items: center;
    justify-content: center;
    gap: 0;
    border: 1px solid var(--line);
    background: var(--raised);
    color: var(--text);
    cursor: pointer;
    /* Holding must not scroll, select or open the long-press menu. */
    touch-action: none;
    user-select: none;
    -webkit-user-select: none;
    -webkit-touch-callout: none;
  }
  .arrow:disabled {
    cursor: default;
    opacity: 0.45;
  }
  .arrow.held {
    border-color: var(--accent);
    background: color-mix(in srgb, var(--accent) 22%, var(--raised));
  }
  .letter {
    font-size: 12px;
    line-height: 14px;
    font-weight: 600;
    color: var(--muted);
  }
  .north {
    grid-area: 1 / 2;
  }
  .east {
    grid-area: 2 / 1;
  }
  .west {
    grid-area: 2 / 3;
  }
  .south {
    grid-area: 3 / 2;
  }
  .center {
    grid-area: 2 / 2;
    display: grid;
    place-items: center;
    border: 1px dashed var(--line);
    color: var(--muted);
    font-size: 13px;
  }
  .warning {
    color: var(--warning);
  }
  p {
    margin: 0;
    text-align: center;
  }
</style>
