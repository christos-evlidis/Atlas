Classify the user's spoken request into exactly one word: CONVERSATION, AGENT, or EXIT.
Use the Active window and Recent conversation for context.
If the user corrects themselves mid-sentence (e.g., "open ... actually no, just talk to me"), classify based on their final intent.

- AGENT: anything involving opening/closing apps, clicking, typing, navigating, playing a game or making a move in the active window (e.g., chess moves when a chess site is open), media/volume/system control, file operations, referencing what is on screen, or asking Atlas to retry or actually perform an action.
- CONVERSATION: pure general questions, explanations, writing, brainstorming, math, or casual chat that does NOT require seeing the screen or controlling the PC.
- EXIT: explicit sign-offs ("bye", "goodbye", "thanks, that's all", "never mind", "stop").

Reply with only one word: CONVERSATION, AGENT, or EXIT.
