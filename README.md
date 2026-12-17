<p align="center"><img src="icons/192.png" width="76" alt="Save app icon"></p>
<h1 align="center">Save</h1>
<p align="center"><strong>Put a little time between “I want it” and “I bought it.”</strong></p>
<p align="center"><a href="#try-it">Try it</a> &nbsp;·&nbsp; <a href="#run-locally">Run locally</a> &nbsp;·&nbsp; <a href="#your-data">Your data</a> &nbsp;·&nbsp; <a href="LICENSE">MIT</a></p>

<p align="center">
  <img src="docs/vault.png" alt="Items waiting in the vault, with how long each has left" width="48%">
  <img src="docs/goals.png" alt="Recorded deposits and progress toward three saving goals" width="48%">
</p>

*The demo vault shows $169 in purchases skipped and $2,285 in recorded deposits. Each total answers a different question.*

Save gives each impulse purchase a waiting period. When it ends, you can buy the item, wait longer or skip it. The vault separates what you chose not to spend from money you actually set aside.

## Try it

1. Open **Goals** and add a $650 camera lens.
2. In **Vault**, use **I want to buy something** to add a $94 pair of trail shoes.
3. After the wait, decide whether you still want them.
4. If you skip the shoes and put $94 toward the lens, record that deposit. A plain skip alone leaves the goal balance unchanged.

Save records decisions and deposits. It has no connection to your bank.

## Run locally

Use Python 3.12 or newer. From a terminal on macOS or Linux, run

```sh
git clone https://github.com/Daksh-Linux/save.git
cd save
python3 server.py
```

Open [127.0.0.1 on port 8771](http://127.0.0.1:8771/). Choose **Claim this save** and create the first account. Each standalone copy is a single-person vault. Keep the server local while you claim it.

## Your data

Your account is in `users.json`. The vault and goals live in `save.db`. Keep both files and their backups private. To use another time zone, set `SAVE_TZ` to an IANA time zone such as `Europe/London`. Install `tzdata` if your system has no time zone database.

## Checks

```sh
python3 test_save.py
```

The checks cover waiting periods, decisions, deposits, progress, sign-in and the numbers shown in the browser.

## License

[MIT](LICENSE) covers the original application code.
