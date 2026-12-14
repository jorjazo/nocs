<script lang="ts" generics="T extends string">
  let {
    label,
    options,
    value,
    disabled = false,
    onchange,
  }: {
    // Accessible name of the group.
    label: string;
    // An option may be disabled on its own (one the device cannot take).
    options: readonly { value: T; label: string; disabled?: boolean }[];
    value: T;
    disabled?: boolean;
    onchange: (value: T) => void;
  } = $props();

  let group: HTMLDivElement;

  // When the options scroll sideways, keep the selected one in view (a mount's
  // ten speeds, a wheel's slots), without scrolling anything else.
  $effect(() => {
    void value;
    const selected = group.querySelector<HTMLElement>('[aria-checked="true"]');
    if (!selected) return;
    const left = selected.offsetLeft;
    const right = left + selected.offsetWidth;
    if (left < group.scrollLeft) group.scrollLeft = left;
    else if (right > group.scrollLeft + group.clientWidth) group.scrollLeft = right - group.clientWidth;
  });
</script>

<div class="segmented" role="radiogroup" aria-label={label} bind:this={group}>
  {#each options as option (option.value)}
    <button
      type="button"
      role="radio"
      aria-checked={option.value === value}
      class:selected={option.value === value}
      disabled={disabled || option.disabled}
      onclick={() => onchange(option.value)}>
      {option.label}
    </button>
  {/each}
</div>

<style>
  /* Many options (a filter wheel's slots) scroll sideways rather than shrink
     below the touch size. */
  .segmented {
    position: relative;
    display: flex;
    gap: var(--space-1);
    padding: 3px;
    border: 1px solid var(--line);
    border-radius: var(--radius);
    background: var(--raised);
    overflow-x: auto;
    scrollbar-width: none;
  }
  button {
    flex: 1 0 auto;
    min-width: var(--touch);
    min-height: 32px;
    padding: 0 var(--space-3);
    border: 0;
    border-radius: var(--radius-sm);
    background: transparent;
    color: var(--muted);
    font-size: 13px;
    font-weight: 500;
    cursor: pointer;
  }
  button:disabled {
    cursor: default;
    opacity: 0.55;
  }
  .selected {
    background: var(--accent);
    color: var(--on-accent);
    font-weight: 600;
  }
</style>
