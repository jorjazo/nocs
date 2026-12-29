<script lang="ts">
  import { untrack } from "svelte";
  import { formatPlain, parseNumber } from "../lib/format";
  import { i18n } from "../lib/i18n";

  // A number typed by hand that may be left empty (null). `valid` is false
  // while the text is not a number within range, so the form can refuse to save.
  // `parse` reads other forms of it (an angle in degrees, minutes and seconds).
  // With `onchange` the value stays the owner's: what is typed, once valid, goes there
  // only, and the field shows what the value becomes from elsewhere (another device).
  let {
    label,
    value = $bindable(),
    valid = $bindable(true),
    min,
    max,
    unit,
    hint,
    placeholder,
    parse = parseNumber,
    inputmode = "decimal",
    onchange,
  }: {
    label: string;
    value: number | null;
    valid?: boolean;
    min: number;
    max: number;
    unit?: string;
    hint?: string;
    placeholder?: string;
    parse?: (text: string) => number | null;
    inputmode?: "decimal" | "text";
    onchange?: (value: number | null) => void;
  } = $props();

  const id = $props.id();
  const t = $derived(i18n.t);
  let text = $state(shown(value));
  const parsed = $derived(parse(text));
  const error = $derived(problem(text));

  function shown(number: number | null): string {
    return number === null ? "" : formatPlain(number, i18n.locale, 6);
  }
  function problem(typed: string): string {
    if (typed.trim() === "") return "";
    const number = parse(typed);
    if (number === null) return i18n.t.live.invalid;
    if (number >= min && number <= max) return "";
    return i18n.t.live.outOfRange(formatPlain(min, i18n.locale), formatPlain(max, i18n.locale));
  }

  $effect(() => {
    valid = !error;
    if (!onchange) value = error ? null : parsed;
  });

  // The value as this field last knew it: another one came from elsewhere.
  let known = untrack(() => value);
  $effect(() => {
    if (!onchange || value === known) return;
    known = value;
    text = shown(value);
  });
  function typed(event: Event & { currentTarget: HTMLInputElement }): void {
    const now = event.currentTarget.value;
    if (!onchange || problem(now)) return;
    known = parse(now);
    onchange(known);
  }
</script>

<div class="field">
  <label class="label" for={id}>{label}</label>
  <div class="control" class:invalid={!!error}>
    <input
      {id}
      type="text"
      {inputmode}
      autocomplete="off"
      {placeholder}
      bind:value={text}
      oninput={typed}
      aria-invalid={error ? true : undefined}
      aria-describedby={error || hint ? `${id}-note` : undefined} />
    {#if unit}<span class="unit" aria-hidden="true">{unit}</span>{/if}
  </div>
  {#if error || hint}<p class="note" class:error={!!error} id="{id}-note">{error || hint}</p>{/if}
</div>

<style>
  .field {
    display: flex;
    flex-direction: column;
    gap: var(--space-2);
    min-width: 0;
  }
  .label {
    color: var(--muted);
    font-size: 15px;
    font-weight: 500;
  }
  .control {
    display: flex;
    align-items: center;
    min-height: var(--primary-height);
    padding-right: var(--space-4);
    border: 1px solid var(--line);
    background: var(--surface);
  }
  .control:focus-within {
    border-color: var(--accent);
  }
  .control.invalid {
    border-color: var(--error);
  }
  input {
    flex: 1;
    min-width: 0;
    min-height: var(--primary-height);
    padding: 0 var(--space-4);
    border: 0;
    background: transparent;
    font-family: var(--font-mono);
    font-size: 17px;
    outline: none;
  }
  .unit {
    color: var(--muted);
    font-family: var(--font-mono);
  }
  .note {
    color: var(--muted);
    font-size: 13px;
    line-height: 18px;
  }
  .note.error {
    color: var(--error);
  }
</style>
