# Repository instructions

## Testing bugs and new features

Add or extend automated tests in `tests/` whenever you discover a bug or implement a feature. Do this as part of the change without waiting for a separate request.

- For a bug, write a focused regression test that reproduces the reported behavior. Run it before applying the fix, confirm it fails for the expected reason, then run it again to verify the fix.
- For a new feature, add unit tests for the user-visible behavior, including relevant boundary cases and failure paths.
- For either kind of change, add a property test when a rule should hold across a range of inputs or sequences of actions. For example, retrying a batch of cards should preserve every original card exactly once. Exercise the rule with deterministic cases using `unittest.subTest`, or use a fixed seed when generating inputs.
- Extend an existing test when it already exercises the affected behavior. Use temporary directories for files and mock external providers so tests run independently of personal data and API keys.
- Run the affected tests during development and the full suite with `python run.py -m unittest discover tests -v` before calling the change complete. Report any failures or tests you could not run.
