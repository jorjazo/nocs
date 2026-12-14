<script lang="ts">
  // A destructive action that needs a second tap within a few seconds, in place,
  // instead of a browser dialog.
  import Button from "./Button.svelte";
  import Icon from "./Icon.svelte";
  import type { IconName } from "./icons";

  let {
    label,
    confirmLabel,
    busy = false,
    disabled = false,
    small = false,
    icon,
    onconfirm,
  }: {
    label: string;
    confirmLabel: string;
    busy?: boolean;
    disabled?: boolean;
    small?: boolean;
    // Shown alone (the label is its accessible name) until the first tap.
    icon?: IconName;
    onconfirm: () => void;
  } = $props();

  let armed = $state(false);
  let timer: ReturnType<typeof setTimeout> | undefined;

  function press(): void {
    clearTimeout(timer);
    if (armed) {
      armed = false;
      onconfirm();
      return;
    }
    armed = true;
    timer = setTimeout(() => (armed = false), 4000);
  }

  $effect(() => () => clearTimeout(timer));
</script>

<span aria-live="polite">
  <Button
    variant={armed ? "danger" : "secondary"}
    {busy}
    {disabled}
    {small}
    label={icon && !armed ? label : undefined}
    onclick={press}>
    {#if icon && !armed}<Icon name={icon} size={18} />{:else}{armed ? confirmLabel : label}{/if}
  </Button>
</span>
