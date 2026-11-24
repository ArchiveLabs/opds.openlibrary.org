# Agent instructions

## Pin pyopds2_openlibrary in requirements.txt

The service installs pyopds2_openlibrary from GitHub at the commit that
`requirements.txt` names. A change here that needs a new commit of
pyopds2_openlibrary must also move that pin.

1. Commit the change in pyopds2_openlibrary first.
2. In `requirements.txt`, set the pin to the full hash of that commit.
3. Commit the pin as its own commit, with the subject
   `build: pin pyopds2_openlibrary with <what the commit adds>`.

Do this in the same series as the change that needs it. If you do not
move the pin, the deployed service imports the old library and does not
start, or it serves the old behavior.

Run the tests against the local library before you commit:

```bash
PYTHONPATH=../pyopds2_openlibrary pytest tests/ -m "not e2e"
```
