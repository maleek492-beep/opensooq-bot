name: OpenSooq owner rentals

on:
  schedule:
    - cron: "*/15 * * * *"   # كل 15 دقيقة: الإعلانات الجديدة لديسكورد
    - cron: "5 17 * * *"     # 9:05 مساءً بتوقيت مسقط: تحديث كامل + ملف الإكسل
  workflow_dispatch:
    inputs:
      backfill:
        description: "ابدأ من الصفر: اسحب كل الإعلانات وأرسل إكسل (1 = نعم)"
        required: false
        default: "0"
      report:
        description: "أرسل ملف الإكسل الآن (1 = نعم)"
        required: false
        default: "0"

permissions:
  contents: write

concurrency:
  group: opensooq-owner-bot
  cancel-in-progress: false

jobs:
  run:
    runs-on: ubuntu-latest
    timeout-minutes: 150
    steps:
      - uses: actions/checkout@v4

      - uses: actions/setup-python@v5
        with:
          python-version: "3.12"
          cache: pip

      - run: pip install -r requirements.txt

      - name: Run bot
        env:
          DISCORD_WEBHOOK_URL: ${{ secrets.DISCORD_WEBHOOK_URL_OPENSOOQ }}
          DISCORD_WEBHOOK_URL_COMMERCIAL: ${{ secrets.DISCORD_WEBHOOK_URL_OPENSOOQ_COMMERCIAL }}
          BACKFILL: ${{ github.event.inputs.backfill || '0' }}
          REPORT: ${{ (github.event.schedule == '5 17 * * *' || github.event.inputs.report == '1') && '1' || '0' }}
        run: python opensooq_owner_bot.py

      - name: Save state, inventory and Excel
        if: always()
        run: |
          git add seen.json listings.json reports/ 2>/dev/null || true
          if [ -n "$(git diff --cached --name-only)" ]; then
            git config user.name "opensooq-bot"
            git config user.email "bot@users.noreply.github.com"
            git commit -m "update listings [skip ci]"
            for i in 1 2 3; do
              git pull --rebase -X theirs && git push && break
              sleep 5
            done
          fi

      - name: Upload debug page if blocked
        if: failure()
        uses: actions/upload-artifact@v4
        with:
          name: debug-page
          path: debug/
          if-no-files-found: ignore
