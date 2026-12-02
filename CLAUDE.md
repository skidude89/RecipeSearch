# RecipeSearch

- The version lives in `recipesearch/__init__.py` (`__version__`) and shows in the page footer (via `/api/status`).
- It must change with every commit. `.githooks/pre-commit` bumps the patch number automatically
  (enabled with `git config core.hooksPath .githooks`). For a bigger change, edit the minor/major number
  by hand before committing; the hook then only adds one to the patch.
