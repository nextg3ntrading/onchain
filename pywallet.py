#!/usr/bin/env python3
"""
PyWallet — single-file TUI wallet manager.

  python pywallet.py

Features
  [n] create new wallet   (encrypted keystore on disk, password protected)
  [i] import private key   (same encrypted store)
  [r] refresh balances     (native ETH + configured ERC-20s)
  [s] send ETH / token     (password unlock -> sign -> broadcast -> logged)
  [h] history              (local outgoing log + on-chain scan of recent
                             blocks for incoming AND outgoing txs)
  [q] quit
"""

import os, json, time
from pathlib import Path
from web3 import Web3
from decimal import Decimal
from textual.app import App, ComposeResult
from textual.containers import Vertical, Horizontal
from textual.screen import ModalScreen
from textual.widgets import Header, Footer, Static, Input, DataTable, Button

# ============================ CONFIG =========================================
RPC_URL = "https://arb-sepolia.g.alchemy.com/v2/YOUR_KEY"
CHAIN_ID = 421614                       # arbitrum sepolia — change freely
CHAIN_NAME = "arbitrum-sepolia"

# ERC-20s to track (address, symbol, decimals) — edit per chain
TOKENS = [
    ("0x94a9D9AC8a22534E3FaCa9f4e7E2D2C1cd89942a", "USDC", 6),   # Aave test USDC
    ("0x82aF49447D8a07e3bd95BD0d56f35241523fBab1", "WETH", 18), # mainnet arb WETH; ok on testnet too if listed
]

DATA_DIR   = Path.home() / ".pywallet"
WALLET_DIR = DATA_DIR / "wallets"
TXLOG      = DATA_DIR / "tx_log.json"
SCAN_BLOCKS = 2000          # blocks scanned for history (keep small on mainnet!)
# ============================================================================

WALLET_DIRS = [Path.home() / ".pywallet" / "wallets", DATA_DIR / "wallets"]
WALLET_DIR = WALLET_DIRS[0]
for d in WALLET_DIRS:
    d.mkdir(parents=True, exist_ok=True)

ERC20_ABI = [
    {"name": "balanceOf", "type": "function", "stateMutability": "view",
     "inputs": [{"name": "", "type": "address"}],
     "outputs": [{"name": "", "type": "uint256"}]},
    {"name": "decimals", "type": "function", "stateMutability": "view",
     "inputs": [], "outputs": [{"name": "", "type": "uint8"}]},
    {"name": "transfer", "type": "function", "stateMutability": "nonpayable",
     "inputs": [{"name": "to", "type": "address"}, {"name": "v", "type": "uint256"}],
     "outputs": [{"name": "", "type": "bool"}]},
]

w3 = Web3(Web3.HTTPProvider(RPC_URL))

# ---------------------------------------------------------------- helpers --
def fmt_units(raw, dec):
    return str(Decimal(raw).scaleb(-dec).quantize(Decimal(10) ** -min(dec, 8)))

def load_log():
    if TXLOG.exists():
        return json.load(open(TXLOG))
    return []

def save_log_entry(e):
    log = load_log()
    log.append(e)
    json.dump(log, open(TXLOG, "w"), indent=1)

def scan_chain_history(addr, blocks=SCAN_BLOCKS):
    """Last N blocks: incoming AND outgoing native transfers for addr."""
    addr = addr.lower()
    latest = w3.eth.block_number
    rows = []
    for b in range(max(0, latest - blocks), latest + 1):
        try:
            blk = w3.eth.get_block(b, full_transactions=True)
        except Exception:
            continue
        for tx in blk.transactions:
            if (tx["to"] and tx["to"].lower() == addr) or \
               (tx["from"] and tx["from"].lower() == addr):
                direction = "IN " if tx["to"] and tx["to"].lower() == addr else "OUT"
                rows.append((b, direction, tx["hash"].hex(),
                             tx["from"], tx["to"], tx["value"], 18, "ETH"))
    return rows

# ---------------------------------------------------------------- modals ---
class PromptModal(ModalScreen):
    """One or more labeled inputs -> returns list of strings (or None=cancel)."""
    def __init__(self, fields, password=False):
        super().__init__()
        self.fields, self.password, self.values = fields, password, []

    def compose(self) -> ComposeResult:
        with Vertical(id="dlg"):
            for label, placeholder in self.fields:
                yield Static(label)
                inp = Input(placeholder=placeholder)
                if self.password:
                    inp.password = True
                yield inp
            with Horizontal():
                yield Button("OK", id="ok", variant="primary")
                yield Button("Cancel", id="cancel")

    def on_button_pressed(self, event):
        if event.button.id == "ok":
            self.dismiss([i.value for i in self.query(Input)])
        else:
            self.dismiss(None)

class ConfirmModal(ModalScreen):
    def __init__(self, msg):
        super().__init__()
        self.msg = msg
    def compose(self):
        with Vertical(id="dlg"):
            yield Static(self.msg)
            with Horizontal():
                yield Button("Confirm", id="ok", variant="error")
                yield Button("Cancel", id="cancel")
    def on_button_pressed(self, event):
        self.dismiss(event.button.id == "ok")

# ---------------------------------------------------------------- main app -
class PyWallet(App):
    TITLE = "PyWallet"
    BINDINGS = [
        ("n", "new_wallet",  "New wallet"),
        ("i", "import_key",  "Import key"),
        ("r", "refresh",     "Refresh"),
        ("s", "send",        "Send"),
        ("h", "history",     "History"),
        ("q", "quit",        "Quit"),
    ]
    CSS = """
    #dlg { width: 60; height: auto; padding: 1 2; background: $surface;
           border: thick $primary; }
    #main { padding: 1 2; }
    #status { color: $success; }
    DataTable { height: 1fr; }
    """

    def __init__(self):
        super().__init__()
        self.acct = None          # unlocked local account object
        self.balances = {}
        self.history_rows = []

    # ---------------- layout ----------------
    def compose(self) -> ComposeResult:
        yield Header()
        with Vertical(id="main"):
            yield Static("", id="wallet_info")
            yield Static("", id="balances")
            yield Static("─"*70, id="rule")
            yield Static("Activity (local log + on-chain scan)", id="act_hdr")
            yield DataTable(id="history")
        yield Footer()

    def on_mount(self):
        table = self.query_one("#history", DataTable)
        table.add_columns("Block", "Dir", "Token", "Amount", "Hash", "Status")
        self.auto_load_wallet()
        self.action_refresh()

    # ---------------- wallet mgmt ----------------
    def keystore_files(self):
        return sorted(f for d in WALLET_DIRS for f in d.glob("UTC--*")
                      if f.is_file())

    def auto_load_wallet(self):
        files = self.keystore_files()
        if not files:
            self.notify("No wallet found — press [n] to create one")
            self.update_info("no wallet")
            return
        path = files[-1]
        try:
            keystore = json.loads(Path(path).read_text())
        except Exception:
            self.notify(f"Bad keystore {path}", severity="error")
            return
        address = Web3.to_checksum_address(keystore["address"])
        self.notify(f"Loaded {address} — locked. Sending will ask password.")
        self.update_info(address, locked=True)

    def update_info(self, address, locked=False):
        state = "🔒 locked" if locked else "🔓 unlocked"
        self.query_one("#wallet_info", Static).update(
            f"Wallet: {address}   [{state}]   chain: {CHAIN_NAME} (id {CHAIN_ID})")

    async def action_new_wallet(self):
        fields = await self.push_screen_wait(
            PromptModal([("Password for new wallet:", "strong passphrase…"),
                         ("Repeat password:", "")], password=True))
        if not fields or not fields[0] or fields[0] != fields[1]:
            self.notify("Passwords empty or mismatched", severity="error")
            return
        acct = w3.eth.account.create()
        keystore = acct.encrypt(fields[0])
        path = WALLET_DIR / f"UTC--{time.strftime('%Y-%m-%dT%H-%M-%S')}--{acct.address}"
        path.write_text(keystore if isinstance(keystore, str) else json.dumps(keystore))
        self.acct = acct      # keep unlocked for this session
        self.update_info(acct.address, locked=False)
        self.notify(f"New wallet: {acct.address}")
        self.action_refresh()

    async def action_import_key(self):
        fields = await self.push_screen_wait(
            PromptModal([("Private key (hex):", "0x…"),
                         ("Encrypting password:", "")], password=True))
        if not fields or not fields[0]:
            return
        try:
            acct = w3.eth.account.from_key(fields[0].strip())
        except Exception as e:
            self.notify(f"Bad key: {e}", severity="error"); return
        keystore = acct.encrypt(fields[1])
        path = WALLET_DIR / f"UTC--{time.strftime('%Y-%m-%dT%H-%M-%S')}--{acct.address}"
        path.write_text(keystore if isinstance(keystore, str) else json.dumps(keystore))
        self.acct = acct
        self.update_info(acct.address, locked=False)
        self.notify(f"Imported: {acct.address}")
        self.action_refresh()

    async def unlock_or_none(self):
        """If locked, prompt password once; return account or None."""
        if self.acct:
            return self.acct
        files = self.keystore_files()
        if not files:
            self.notify("Create/import a wallet first", severity="error"); return None
        pw = await self.push_screen_wait(
            PromptModal([("Unlock password:", "")], password=True))
        if not pw or not pw[0]:
            return None
        try:
            self.acct = w3.eth.account.decrypt(
                Path(files[-1]).read_text(), pw[0])
            self.update_info(self.acct.address, locked=False)
            return self.acct
        except Exception:
            self.notify("Wrong password", severity="error"); return None

    # ---------------- balances ----------------
    def action_refresh(self):
        self.run_worker(self.do_refresh, thread=True, exclusive=True)

    def do_refresh(self):
        files = self.keystore_files()
        if not files:
            return
        keystore = json.loads(Path(files[-1]).read_text())
        address = Web3.to_checksum_address(keystore["address"])
        self.call_from_thread(self.update_info, address,
                              locked=(self.acct is None))

        bal = {"ETH": fmt_units(w3.eth.get_balance(address), 18)}
        for taddr, sym, dec in TOKENS:
            try:
                taddr_c = Web3.to_checksum_address(taddr)
                raw = w3.eth.contract(address=taddr_c, abi=ERC20_ABI) \
                        .functions.balanceOf(address).call()
                bal[sym] = fmt_units(raw, dec)
            except Exception:
                bal[sym] = "—"
        self.balances = bal

        def render():
            lines = [f"  {sym:<8} {amt:>20}" for sym, amt in bal.items()]
            self.query_one("#balances", Static).update("\n".join(lines) or "no wallet")
            self.load_local_history()
        self.call_from_thread(render)

    # ---------------- send ----------------
    async def action_send(self):
        acct = await self.unlock_or_none()
        if not acct:
            return
        sym_choices = ["ETH"] + [t[1] for t in TOKENS]
        fields = await self.push_screen_wait(
            PromptModal([(f"To address:", "0x…"),
                         (f"Amount (token: {'/'.join(sym_choices)}):", "0.0"),
                         (f"Which token ({'/'.join(sym_choices)}):", "ETH")]))
        if not fields or len(fields) < 3 or not fields[0] or not fields[1]:
            return
        to_addr, amount_s, token_choice = fields[0].strip(), fields[1].strip(), fields[2].strip().upper()

        if token_choice == "ETH":
            value = Web3.to_wei(amount_s, "ether")
            confirm = f"Send {amount_s} ETH to {to_addr}?"
        else:
            tok = next(t for t in TOKENS if t[1] == token_choice)
            value = int(Decimal(amount_s) * 10 ** tok[2])
            confirm = f"Send {amount_s} {token_choice} to {to_addr}?"

        if not Web3.is_address(to_addr):
            self.notify("Invalid address", severity="error"); return
        if not await self.push_screen_wait(ConfirmModal(confirm + "\n(this spends real gas)")):
            return

        try:
            nonce = w3.eth.get_transaction_count(acct.address)
            if token_choice == "ETH":
                tx = {"from": acct.address, "to": Web3.to_checksum_address(to_addr),
                      "value": value, "nonce": nonce,
                      "gas": 21_000, "gasPrice": w3.eth.gas_price,
                      "chainId": CHAIN_ID}
                signed = acct.sign_transaction(tx)
                h = w3.eth.send_raw_transaction(signed.raw_transaction)
            else:
                taddr = Web3.to_checksum_address(tok[0])
                fn = w3.eth.contract(address=taddr, abi=ERC20_ABI) \
                       .functions.transfer(Web3.to_checksum_address(to_addr), value)
                tx = fn.build_transaction({"from": acct.address, "nonce": nonce,
                                           "gas": 80_000, "gasPrice": w3.eth.gas_price,
                                           "chainId": CHAIN_ID})
                signed = acct.sign_transaction(tx)
                h = w3.eth.send_raw_transaction(signed.raw_transaction)

            rcpt = w3.eth.wait_for_transaction_receipt(h, timeout=180)
            status = "✅" if rcpt.status == 1 else "❌ reverted"
            save_log_entry({"block": rcpt.blockNumber, "hash": h.hex(),
                           "to": to_addr, "amount": amount_s,
                           "token": token_choice,
                           "status": "ok" if rcpt.status == 1 else "reverted"})
            self.notify(f"tx {status}: {h.hex()}")
            self.action_refresh()
        except Exception as e:
            self.notify(f"send failed: {str(e)[:80]}", severity="error")

    # ---------------- history ----------------
    def load_local_history(self):
        table = self.query_one("#history", DataTable)
        table.clear()
        for e in load_log():
            table.add_row(str(e.get("block", "")), "OUT", e.get("token", ""),
                          e.get("amount", ""), e.get("hash", ""), e.get("status", ""))

    async def action_history(self):
        files = self.keystore_files()
        if not files:
            return
        address = Web3.to_checksum_address(
            json.loads(Path(files[-1]).read_text())["address"])
        self.notify(f"Scanning last {SCAN_BLOCKS} blocks (can take a while)…")
        rows = await self.run_in_thread(scan_chain_history, address)
        table = self.query_one("#history", DataTable)
        table.clear()
        # newest first
        for b, d, h, f, t, val, dec, sym in sorted(rows, reverse=True):
            table.add_row(f"{b:,}", d, sym, fmt_units(val, dec), h, "on-chain")
        for e in load_log():   # append local sends too
            table.add_row(str(e.get("block", "")), "OUT", e.get("token", ""),
                          e.get("amount", ""), e.get("hash", ""), e.get("status", ""))
        self.notify(f"Found {len(rows)} on-chain txs + local log")

if __name__ == "__main__":
    assert w3.is_connected(), "RPC connection failed — check RPC_URL"
    PyWallet().run()
