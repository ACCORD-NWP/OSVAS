# HARPSCRIPTS git-apply patches

Use these patch files to apply the OSVAS HARPSCRIPTS changes directly via `git apply`.

From the repository root:

```bash
bash patches/harpscripts/apply_harpscripts_patches.sh
```

The script changes into `HARPSCRIPTS`, checks that every patch applies, then applies
the patch files in order. Run it against a clean checkout to avoid mixing in local
changes.

If a check fails, no patches have been applied; restore or reclone `HARPSCRIPTS`
before retrying.
