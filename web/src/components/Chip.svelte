<script lang="ts" module>
  export type Tone = "ok" | "accent" | "info" | "warning" | "error" | "neutral";
</script>

<script lang="ts">
  import type { Snippet } from "svelte";
  // A status: a pill in its tone's container color with a word that says it, so
  // status is never color alone.
  let { tone = "neutral", children }: { tone?: Tone; children: Snippet } = $props();
</script>

<span class="chip {tone}">{@render children()}</span>

<style>
  .chip {
    display: inline-flex;
    align-items: center;
    min-height: 24px;
    padding: 0 10px;
    border: 1px solid transparent;
    border-radius: 999px;
    font-size: 12px;
    line-height: 16px;
    font-weight: 500;
    white-space: nowrap;
  }
  .ok {
    background: var(--ok-container);
    color: var(--on-ok-container);
  }
  .accent {
    background: var(--accent-container);
    color: var(--on-accent-container);
  }
  .info {
    background: var(--info-container);
    color: var(--on-info-container);
  }
  .warning {
    background: var(--warning-container);
    color: var(--on-warning-container);
  }
  .error {
    background: var(--error-container);
    color: var(--on-error-container);
  }
  .neutral {
    border-color: var(--line);
    background: var(--raised);
    color: var(--muted);
  }
</style>
