import type { AgentAvatar, UserAvatar } from './engine-contracts.generated.ts'
import type { TranslationKey } from './i18n/catalog.ts'

/** What the engine's drawings show, for the people who cannot see them. */
export const agentAvatarNames = {
  crab: 'Crab', owl: 'Owl', fox: 'Fox', octopus: 'Octopus', cat: 'Cat',
  bear: 'Bear', frog: 'Frog', penguin: 'Penguin', rabbit: 'Rabbit', robot: 'Robot',
  lion: 'Lion', panda: 'Panda', elephant: 'Elephant', whale: 'Whale', turtle: 'Turtle',
  bee: 'Bee', unicorn: 'Unicorn', alien: 'Alien', ghost: 'Ghost', astronaut: 'Astronaut',
} as const satisfies Record<AgentAvatar, TranslationKey>

export const userAvatarNames = {
  sun: 'Sun', moon: 'Moon', star: 'Star', cloud: 'Cloud', rainbow: 'Rainbow',
  mountain: 'Mountain', wave: 'Wave', tree: 'Tree', cactus: 'Cactus', flower: 'Flower',
  mushroom: 'Mushroom', strawberry: 'Strawberry', avocado: 'Avocado', pineapple: 'Pineapple', teacup: 'Teacup',
  balloon: 'Balloon', rocket: 'Rocket', planet: 'Planet', lighthouse: 'Lighthouse', snowman: 'Snowman',
} as const satisfies Record<UserAvatar, TranslationKey>
