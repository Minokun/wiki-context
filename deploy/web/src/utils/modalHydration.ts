export interface ModalHydrationTransition {
  shouldHydrate: boolean;
  nextHydrated: boolean;
}

export function resolveModalHydration(params: {
  open: boolean;
  alreadyHydrated: boolean;
  hasData: boolean;
}): ModalHydrationTransition {
  if (!params.open) {
    return { shouldHydrate: false, nextHydrated: false };
  }
  if (params.alreadyHydrated || !params.hasData) {
    return { shouldHydrate: false, nextHydrated: params.alreadyHydrated };
  }
  return { shouldHydrate: true, nextHydrated: true };
}
