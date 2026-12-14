// Arrow keys in a group of radio rows (buttons with role="radio"): the next or the
// previous row, wrapping around, takes the focus and is chosen.

const STEPS: Record<string, number> = { ArrowDown: 1, ArrowRight: 1, ArrowUp: -1, ArrowLeft: -1 };

export function radioKeydown(event: KeyboardEvent, group: HTMLElement | undefined): void {
  const step = STEPS[event.key];
  if (step === undefined || !group) return;
  event.preventDefault();
  const radios = [...group.querySelectorAll<HTMLElement>('[role="radio"]')];
  if (radios.length === 0) return;
  const now = radios.findIndex((radio) => radio === document.activeElement);
  const next = radios[now === -1 ? 0 : (now + step + radios.length) % radios.length];
  next?.focus();
  next?.click();
}
