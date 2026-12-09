export const forceConfig = {
  /** Short local ties keep each constellation compact. */
  linkDistance: 92,
  /** Bridge ties are deliberately long so they read as bridges, not glue. */
  crossCommunityLinkDistance: 260,
  /** More repulsion gives the labels and constellation cores room to breathe. */
  chargeStrength: -260,
  /** Pull each node back toward its community's screen-space centroid. */
  communityStrength: 0.2,
  collisionRadius: 8,
  centerStrength: 0.08,
  /** At 60fps this gives the first-view bloom roughly two seconds. */
  cooldownTicks: 135,
  cooldownTime: 2600,
  warmupTicks: 0,
  velocityDecay: 0.86,
  alphaDecay: 0.04
};
