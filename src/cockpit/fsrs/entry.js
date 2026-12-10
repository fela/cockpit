import { DefaultScheduler, Rating, State } from "ts-fsrs";

// The steps hold as set, as in Anki (FLASH-21): allowModelOverride would let FSRS-7's weights lengthen or skip them.
// A forgotten card comes back after 1 minute, then 10, the way a new card does.
// DefaultScheduler resolves asynchronously, despite its type.
window.CockpitFsrs = {
  scheduler: Promise.resolve(DefaultScheduler({
    version: "FSRS-7", enableFuzz: false, allowModelOverride: false,
    learningSteps: ["1m", "10m"], relearningSteps: ["1m", "10m"],
  })),
  Rating, State, name: "FSRS-7", version: "ts-fsrs 6.0.1",
};
