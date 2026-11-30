<script lang="ts">
  // Copies a text with a tap, where the browser allows it (HTTPS); elsewhere there is
  // no button, and the text beside it is selectable.
  import Button from "./Button.svelte";
  import { i18n } from "../lib/i18n";
  import { canCopy } from "../lib/secure";

  let { text }: { text: string } = $props();

  const t = $derived(i18n.t);
  let outcome = $state<"copied" | "failed" | null>(null);
  let timer: ReturnType<typeof setTimeout> | undefined;
  $effect(() => () => clearTimeout(timer));

  async function copy(): Promise<void> {
    try {
      await navigator.clipboard.writeText(text);
      outcome = "copied";
    } catch {
      outcome = "failed";
    }
    clearTimeout(timer);
    timer = setTimeout(() => (outcome = null), 2000);
  }
</script>

{#if canCopy()}
  <span aria-live="polite">
    <Button variant="text" label={outcome ? undefined : t.copy.label(text)} onclick={() => void copy()}>
      {outcome ? t.copy[outcome] : t.copy.copy}
    </Button>
  </span>
{/if}
