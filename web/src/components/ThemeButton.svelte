<script lang="ts">
  // Switches between the dark theme (the default) and the light one.
  import { i18n } from "../lib/i18n";
  import { prefs } from "../lib/prefs.svelte";
  import Icon from "./Icon.svelte";
</script>

<button
  type="button"
  class="theme"
  aria-label={i18n.t.theme.toggle}
  aria-pressed={prefs.theme === "light"}
  onclick={() => prefs.toggleTheme()}>
  <Icon name={prefs.theme === "light" ? "night" : "sun"} />
</button>

<style>
  .theme {
    flex: none;
    display: grid;
    place-items: center;
    width: var(--touch);
    height: var(--touch);
    border: 1px solid var(--line);
    border-radius: var(--radius);
    background: var(--surface);
    color: var(--text);
    cursor: pointer;
  }
</style>
