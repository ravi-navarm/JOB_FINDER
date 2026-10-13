# India SWE Job Board

A free, public job board of software developer roles open to 1+ years of
experience at ~300 product companies in India. GitHub Actions refreshes it every
10 minutes and publishes it to GitHub Pages.

- Roles: backend, frontend, full-stack, mobile, data, ML/AI, DevOps/SRE, QA/SDET,
  security, embedded. Support, sales, hardware, management and intern roles are
  left out.
- Experience: roles asking up to 3 years (or not stating it) are kept. Change
  `MAX_YEARS_ALLOWED` in `job_finder.py` to adjust.
- Sources: each company's own public job board (Greenhouse, Lever, Ashby,
  SmartRecruiters, Workable, Workday, amazon.jobs). No API keys, no scraping of
  LinkedIn or Naukri.

## Set up (one time, free)

1. Create a **public** repository on GitHub and upload these files, keeping the
   `.github/workflows/update.yml` path.
2. Go to **Settings → Pages** and set **Source** to **GitHub Actions**.
3. Go to the **Actions** tab, open **Update job board**, and click **Run workflow**.
   The first run takes about 5 minutes; after that it runs by itself every 10 minutes.
4. Your site is at `https://<your-username>.github.io/<repo-name>/`.

## Run it on your own computer

```
pip install -r requirements.txt
python job_finder.py
```

Then open `site/index.html`.

## Customise

All settings are at the top of `job_finder.py`: add companies to
`PRODUCT_COMPANIES` (one per line), change the skills used for the fit score in
`SKILLS`, or edit which titles count as software roles.
