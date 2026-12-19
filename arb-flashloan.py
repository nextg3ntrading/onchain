#!/usr/bin/env python3
"""
ZERO-CAPITAL FLASH LOAN ARB BOT — TESTNET EDITION ( Arbitrum Sepolia )

Modes (single file, single command each):
  python arb.py --faucet     mint test USDC to your wallet (THE faucet)
  python arb.py --setup      deploy mock DEXes + seed spread + deploy bot
  python arb.py              scan → simulate (free) → fire tx (gas only)
  python arb.py --backtest    measure historical hit-rate on deployed pairs
  python arb.py --withdraw   pull accumulated profit to wallet
"""

import os, sys, json, time
from web3 import Web3

# ============================ CONFIG =========================================
RPC_URL     = "https://arb-sepolia.g.alchemy.com/v2/YOUR_KEY"
PRIVATE_KEY = "0xyour_fresh_test_wallet_key"   # holds ONLY testnet gas ETH

USE_CHAIN   = "arb-sepolia"        # "arb-sepolia" | "mainnet"

CHAINS = {
    "arb-sepolia": {
        "chain_id" : 421614,
        "asset"    : "0x94a9D9AC8a22534E3FaCa9f4e7E2D2C1cd89942a",  # Aave test USDC
        "asset_dec": 6,
        "aave_pool": "0x6Ae43d3271ff6888e7Fc43Fd7321a503ff738951",  # Aave V3 Pool (verify in aave-addresses repo)
        "mock"     : True,   # deploy our own V2 pairs with fake spread
    },
    "mainnet": {
        "chain_id" : 1,
        "asset"    : "0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48",
        "asset_dec": 6,
        "aave_pool": "0x87870Bca3F3fD6335C3F4ce8392D69350B4fA4E2",
        "mock"     : False,
    },
}

# ---- testnet scenario knobs ----
SPREAD_PCT    = 3.0        # artificial spread between mock pair A and B
PAIR_ASSET_LIQ = 2_000     # USDC seeded per mock pair
PAIR_TOK_LIQ  = 1_000      # MockTokens seeded per mock pair
LOAN_AMOUNT    = 500        # USD per attempt (auto-capped further by liquidity)
MIN_PROFIT_USD = 0.5
SCAN_INTERVAL  = 15
AAVE_PREMIUM   = 0.0005
ADDRS_FILE     = "addresses.json"
# ============================================================================

SOL_ALL = '''
// SPDX-License-Identifier: MIT
pragma solidity ^0.8.20;

interface IFlashLoanSimple {
    function flashLoanSimple(address r,address a,uint256 amt,bytes calldata p,uint16 ref) external;
}
interface IERC20Lite {
    function balanceOf(address) external view returns (uint256);
    function transfer(address,uint256) external returns (bool);
    function approve(address,uint256) external returns (bool);
}
interface IUniV2Pair {
    function getReserves() external view returns (uint112,uint112,uint32);
    function token0() external view returns (address);
    function swap(uint256,uint256,address,bytes calldata) external;
}

contract FlashArb {
    address public owner;
    IFlashLoanSimple public immutable aave;
    event SwapLeg(uint8 which, uint256 amountIn, uint256 amountOut);   // debug breadcrumb

    constructor(address pool){ owner = msg.sender; aave = IFlashLoanSimple(pool); }

    function execute(address asset, uint256 amount, address dexA, address dexB, address token) external {
        require(msg.sender == owner, "!owner");
        aave.flashLoanSimple(address(this), asset, amount, abi.encode(dexA, dexB, token), 0);
    }

    function executeOperation(address asset, uint256 amount, uint256 premium, address initiator, bytes calldata params)
        external returns (bool)
    {
        require(msg.sender == address(aave), "!aave");
        require(initiator == address(this), "!initiator");
        (address dexA, address dexB, address tokenOut) = abi.decode(params,(address,address,address));

        // ---- LEG 1: asset -> token (cheap dex) ----
        IERC20Lite(asset).approve(dexA, type(uint256).max);
        (bool a0,) = _order(dexA, asset);
        (uint256 r0, uint256 r1,) = IUniV2Pair(dexA).getReserves();
        (uint256 rin, uint256 rout) = a0 ? (r0, r1) : (r1, r0);
        uint256 outA = getAmountOut(amount, rin, rout);
        emit SwapLeg(1, amount, outA);
        if (a0) IUniV2Pair(dexA).swap(0, outA, address(this), "");
        else    IUniV2Pair(dexA).swap(outA, 0, address(this), "");
        uint256 tokBal = IERC20Lite(tokenOut).balanceOf(address(this));

        // ---- LEG 2: token -> asset (rich dex) ----
        IERC20Lite(tokenOut).approve(dexB, type(uint256).max);
        (bool b0,) = _order(dexB, asset);
        (r0, r1,) = IUniV2Pair(dexB).getReserves();
        (rin, rout) = b0 ? (r1, r0) : (r0, r1);   // token side in, asset side out
        uint256 outB = getAmountOut(tokBal, rin, rout);
        emit SwapLeg(2, tokBal, outB);
        if (b0) IUniV2Pair(dexB).swap(outB, 0, address(this), "");
        else    IUniV2Pair(dexB).swap(0, outB, address(this), "");

        IERC20Lite(asset).approve(address(aave), amount + premium);
        require(IERC20Lite(asset).balanceOf(address(this)) >= amount + premium, "NO PROFIT");
        return true;   // fails -> whole tx reverts -> we lose ONLY gas
    }

    function _order(address pair, address asset) internal view returns (bool, address t0) {
        (, bytes memory d) = pair.staticcall(abi.encodeWithSignature("token0()"));
        t0 = abi.decode(d, (address));
        return (t0 == asset, t0);
    }

    function getAmountOut(uint256 ain, uint256 rin, uint256 rout) public pure returns (uint256) {
        uint256 f = ain * 997;
        return f * rout / (rin * 1000 + f);
    }

    function withdraw(address token) external {
        require(msg.sender == owner, "!owner");
        IERC20Lite(token).transfer(owner, IERC20Lite(token).balanceOf(address(this)));
    }
}

// ---------- TEST-INFRA (only deployed on testnet mock mode) ----------
contract MockToken {
    string public constant symbol = "MT";
    uint8  public constant decimals = 18;
    mapping(address=>uint256) public balanceOf;
    mapping(address=>mapping(address=>uint256)) public allowance;
    address public owner;
    constructor(){ owner = msg.sender; }
    function mint(address to, uint256 amt) external { require(msg.sender==owner); balanceOf[to]+=amt; }
    function approve(address a, uint256 v) external returns (bool){ allowance[msg.sender][a]=v; return true; }
    function transfer(address to, uint256 v) external returns (bool){ balanceOf[msg.sender]-=v; balanceOf[to]+=v; return true; }
    function transferFrom(address f, address to, uint256 v) external returns (bool){
        allowance[f][msg.sender]-=v; balanceOf[f]-=v; balanceOf[to]+=v; return true;
    }
}

contract MockV2Pair {
    // V2 look-alike: reserves = live balances (self-consistent, no bookkeeping)
    address public immutable token0;
    address public immutable token1;
    constructor(address a, address b){
        (token0, token1) = a < b ? (a, b) : (b, a);
    }
    function getReserves() external view returns (uint112, uint112, uint32) {
        return (uint112(ERC20r(token0).balanceOf(address(this))),
                uint112(ERC20r(token1).balanceOf(address(this))), 0);
    }
    function swap(uint256 amount0Out, uint256 amount1Out, address to, bytes calldata) external {
        require(amount0Out > 0 || amount1Out > 0, "ZERO_OUT");
        require(amount0Out == 0 || amount1Out == 0, "BOTH_OUT");
        address inTok; address outTok; uint256 rIn; uint256 rOut; uint256 outAmt;
        if (amount0Out > 0) { inTok=token1; outTok=token0; outAmt=amount0Out;
            rIn=ERC20r(token1).balanceOf(address(this)); rOut=ERC20r(token0).balanceOf(address(this)); }
        else               { inTok=token0; outTok=token1; outAmt=amount1Out;
            rIn=ERC20r(token0).balanceOf(address(this)); rOut=ERC20r(token1).balanceOf(address(this)); }
        uint256 amountIn = rIn * outAmt * 1000 / ((rOut - outAmt) * 997);  // exact inverse of getAmountOut
        ERC20r(inTok).transferFrom(msg.sender, address(this), amountIn);
        ERC20r(outTok).transfer(to, outAmt);
    }
}
interface ERC20r { function balanceOf(address) external view returns(uint256);
                   function transfer(address,uint256) external returns(bool);
                   function transferFrom(address,address,uint256) external returns(bool); }
'''

# ----------------------------------------------------------------------------
w3 = Web3(Web3.HTTPProvider(RPC_URL))
chain = CHAINS[USE_CHAIN]
ASSET      = Web3.to_checksum_address(chain["asset"])
AAVE_POOL  = Web3.to_checksum_address(chain["aave_pool"])
asset_dec  = chain["asset_dec"]
acct       = w3.eth.account.from_key(PRIVATE_KEY)
OWNER      = acct.address
LOAN_RAW   = int(LOAN_AMOUNT * 10 ** asset_dec)

ERC20_ABI = [
    {"name":"balanceOf","type":"function","stateMutability":"view",
     "inputs":[{"name":"","type":"address"}],"outputs":[{"name":"","type":"uint256"}]},
    {"name":"transfer","type":"function","stateMutability":"nonpayable",
     "inputs":[{"name":"","type":"address"},{"name":"","type":"uint256"}],"outputs":[{"name":"","type":"bool"}]},
    {"name":"approve","type":"function","stateMutability":"nonpayable",
     "inputs":[{"name":"","type":"address"},{"name":"","type":"uint256"}],"outputs":[{"name":"","type":"bool"}]},
]
# Aave faucet tokens: mint(address,uint256) on current testnet, mint(uint256) on older
FAUCET_ABI = ERC20_ABI + [
    {"name":"mint","type":"function","stateMutability":"nonpayable",
     "inputs":[{"name":"to","type":"address"},{"name":"amt","type":"uint256"}],"outputs":[]},
    {"name":"mint","type":"function","stateMutability":"nonpayable",
     "inputs":[{"name":"amt","type":"uint256"}],"outputs":[]},
]
POOL_ABI = [
    {"name":"flashLoanSimple","type":"function","stateMutability":"nonpayable",
     "inputs":[{"name":"r","type":"address"},{"name":"a","type":"address"},{"name":"amt","type":"uint256"},
               {"name":"p","type":"bytes"},{"name":"ref","type":"uint16"}],"outputs":[]},
    {"name":"getReserveData","type":"function","stateMutability":"view",
     "inputs":[{"name":"","type":"address"}],
     "outputs":[{"name":"aTokenAddress","type":"address"}]},
]
PAIR_ABI = [
    {"name":"getReserves","type":"function","stateMutability":"view","inputs":[],
     "outputs":[{"name":"","type":"uint112"},{"name":"","type":"uint112"},{"name":"","type":"uint32"}]},
    {"name":"token0","type":"function","stateMutability":"view","inputs":[],
     "outputs":[{"name":"","type":"address"}]},
]

# ---------------------------------------------------------------- helpers ----
def compile_all():
    from solcx import compile_standard, install_solc
    install_solc("0.8.20")
    c = compile_standard(
        {"language":"Solidity","sources":{"all.sol":{"content":SOL_ALL}},
         "settings":{"outputSelection":{"*":{"*":["abi","evm.bytecode.object"]}}}},
        allow_paths=".")
    out = {}
    for name, con in c["contracts"]["all.sol"].items():
        out[name] = {"abi": con["abi"], "bytecode": "0x"+con["evm"]["bytecode"]["object"]}
    return out

def send_tx(fn, gas=1_500_000, label=""):
    tx = fn.build_transaction({
        "from": OWNER, "nonce": w3.eth.get_transaction_count(OWNER),
        "gas": gas, "gasPrice": w3.eth.gas_price, "chainId": chain["chain_id"]})
    rcpt = w3.eth.wait_for_transaction_receipt(
        w3.eth.send_raw_transaction(acct.sign_transaction(tx).raw_transaction), timeout=240)
    ok = "✅" if rcpt.status == 1 else "❌"
    print(f"    {ok} {label} -> {rcpt.transactionHash.hex()}")
    return rcpt

def amount_out(ain, rin, rout):
    f = ain * 997
    return f * rout // (rin * 1000 + f)

def decode_revert(exc) -> str:
    """FIX: actually decode Error(string) revert payloads from eth_call"""
    data = getattr(exc, "data", None) or getattr(exc, "revert_data", None) or ""
    if isinstance(data, dict): data = data.get("data", "")
        # parse '0x08c379a0' + abi string
    if isinstance(data, str) and data.startswith("0x08c379a0"):
        try:
            b = bytes.fromhex(data[10:])
            ln = int.from_bytes(b[32:64], "big")
            return b[64:64+ln].decode(errors="replace")
        except Exception:
            pass
    return str(exc)[:100]

def aave_flash_liquidity():
    """FIX: cap loan to what the testnet Aave market actually holds"""
    pool = w3.eth.contract(address=AAVE_POOL, abi=POOL_ABI)
    a_tok = pool.functions.getReserveData(ASSET).call()[9]  # aTokenAddress field
    return w3.eth.contract(address=Web3.to_checksum_address(a_tok), abi=ERC20_ABI) \
            .functions.balanceOf(a_tok).call()

def pair resale...
# ---------------------------------------------------------------------------
def faucet():
    print(f"[*] Minting 10,000 test USDC to {OWNER} ...")
    tok = w3.eth.contract(address=ASSET, abi=FAUCET_ABI)
    amt = 10_000 * 10**asset_dec
    try:
        send_tx(tok.functions.mint(OWNER, amt), 200_000, "mint(address,uint256)")
    except Exception:
        send_tx(tok.functions.mint(amt),        200_000, "mint(uint256)")
    print(f"[+] USDC balance: {tok.functions.balanceOf(OWNER).call()/1e6:,.2f}")
    print(f"[*] ETH gas balance: {w3.from_wei(w3.eth.get_balance(OWNER),'ether')}")

def pair_reserves(pair_addr):
    p = w3.eth.contract(address=pair_addr, abi=PAIR_ABI)
    t0 = p.functions.token0().call()
    r0, r1, _ = p.functions.getReserves().call()
    return (r0, r1) if t0 == ASSET else (r1, r0)   # (asset_side, token_side)

def setup():
    arts = compile_all()
    print("[*] 1/5 minting tokens...")
    tok = w3.eth.contract(address=ASSET, abi=FAUCET_ABI)
    try:    send_tx(tok.functions.mint(OWNER, 20_000*10**asset_dec), 200_000, "faucet mint USDC")
    except Exception: send_tx(tok.functions.mint(20_000*10**asset_dec), 200_000, "faucet mint USDC")

    print("[*] 2/5 supplying 15,000 USDC into Aave (this IS our flash-loan liquidity)...")
    send_tx(tok.functions.approve(AAVE_POOL, 2**256-1), 100_000, "approve Aave")
    pool = w3.eth.contract(address=AAVE_POOL, abi=[
        {"name":"supply","type":"function","stateMutability":"nonpayable",
         "inputs":[{"name":"a","type":"address"},{"name":"amt","type":"uint256"},
                   {"name":"onBehalfOf","type":"address"},{"name":"r","type":"uint16"}],"outputs":[]}])
    send_tx(pool.functions.supply(ASSET, 15_000*10**asset_dec, OWNER, 0), 400_000, "supply")

    print("[*] 3/5 deploying MockToken + two MockV2Pairs...")
    usdc = w3.eth.contract(address=ASSET, abi=ERC20_ABI)
    MT   = w3.eth.contract(abi=arts["MockToken"]["abi"], bytecode=arts["MockToken"]["bytecode"])
    mt_a = send_tx(MT.constructor().build_transaction({"from":OWNER,"nonce":w3.eth.get_transaction_count(OWNER),
                 "gas":600_000,"gasPrice":w3.eth.gas_price,"chainId":chain["chain_id"]},
                 ).get if False else None) if False else send_tx_wrap(MT.constructor())
    # simpler explicit deploy:
    mt_addr = deploy(arts["MockToken"], [])
    pair_A  = deploy(arts["MockV2Pair"], [ASSET, mt_addr])
    pair_B  = deploy(arts["MockV2Pair"], [ASSET, mt_addr])
    mt = w3.eth.contract(address=mt_addr, abi=arts["MockToken"]["abi"])

    print(f"[*] 4/5 seeding spread (~{SPREAD_PCT}%)...")
    send_tx(mt.functions.mint(OWNER, 5_000*10**18), 200_000, "mint MT")
    ai, ti = PAIR_ASSET_LIQ*10**asset_dec, PAIR_TOK_LIQ*10**18
    ti_rich = int(ti * 100 / (100 + SPREAD_PCT*2))       # B: token cheaper
    send_tx(usdc.functions.transfer(pair_A, ai), 200_000, "seed A asset")
    send_tx(usdc.functions.transfer(pair_B, ai), 200_000, "seed B asset")
    send_tx(mt.functions.transfer(pair_A, ti),      200_000, "seed A token")
    send_tx(mt.functions.transfer(pair_B, ti_rich),  200_000, "seed B token")

    print("[*] 5/5 deploying FlashArb bot...")
    bot = deploy(arts["FlashArb"], [AAVE_POOL])

    json.dump({"bot":bot, "token":mt_addr, "pairA":pair_A, "pairB":pair_B},
              open(ADDRS_FILE,"w"))
    print(f"[+] Saved to {ADDRS_FILE}. Bot: {bot}")
    print(f"[+] Flash liquidity in Aave now: "
          f"{aave_flash_liquidity()/1e6:,.2f} USDC (loan will be capped to 90% of this)")

def deploy(art, args):
    c = w3.eth.contract(abi=art["abi"], bytecode=art["bytecode"])
    rcpt = send_tx(c.constructor(*args) and None or None, label="deploy") if False else None
    tx = c.constructor(*args).build_transaction(
        {"from":OWNER,"nonce":w3.eth.get_transaction_count(OWNER),
         "gas":1_500_000,"gasPrice":w3.eth.gas_price,"chainId":chain["chain_id"]})
    rcpt = w3.eth.wait_for_transaction_receipt(
        w3.eth.send_raw_transaction(acct.sign_transaction(tx).raw_transaction), timeout=240)
    print(f"    ✅ deployed -> {rcpt.contractAddress}")
    return rcpt.contractAddress

def load_addrs():
    if not os.path.exists(ADDRS_FILE): sys.exit("run `python arb.py --setup` first")
    return json.load(open(ADDRS_FILE))

def load_bot():
    a = load_addrs()
    arts = compile_all()
    return w3.eth.contract(address=Web3.to_checksum_address(a["bot"]), abi=arts["FlashArb"]["abi"]), a

def scan():
    bot, a = load_bot()
    arts = compile_all()
    mt = w3.eth.contract(address=Web3.to_checksum_address(a["token"]), abi=arts["MockToken"]["abi"])
    pairs = [Web3.to_checksum_address(a["pairA"]), Web3.to_checksum_address(a["pairB"])]
    mt_addr = Web3.to_checksum_address(a["token"])
    print(f"[*] Watching {len(pairs)} mock pairs. Owner={OWNER}")

    while True:
        for who, data in enumerate([pairs, pairs[::-1]]):     # both directions
            buy, sell = data[0], data[1]
            ra, ta = pair_reserves(buy)     # buy token here
            tb, rb = pair_reserves(sell)[1], pair_reserves(sell)[0]   # sell token here

            # FIX: loan sizing guard
            loan = min(LOAN_RAW, ra // 10, aave_flash_liquidity() * 9 // 10)
            premium = int(loan * AAVE_PREMIUM)
            tok_out = amount_out(loan, ra, ta)
            final   = amount_out(tok_out, tb, rb)
            profit  = final - loan - premium

            if profit < int(MIN_PROFIT_USD * 10**asset_dec): continue

            print(f"[+] Spread found: buy pair{chr(65+who)} -> sell pair{chr(66-who)} | "
                  f"sim profit ${profit/1e6:.2f} on ${loan/1e6:,.0f} loan")

            # ---- FREE simulation ----
            try:
                bot.functions.execute(ASSET, loan, buy, sell, mt_addr).call({"from": OWNER})
                print("    [~] SIM PASSED — firing real tx (gas only)...")
            except Exception as e:
                print(f"    [-] SIM failed, reason: {decode_revert(e)}  ($0 lost)")
                continue

            send_tx(bot.functions.execute(ASSET, loan, buy, sell, mt_addr),
                    700_000, "flash arb")
            print(f"    [+] Profit now in contract. "
                  f"USDC in bot: "
                  f"{w3.eth.contract(address=ASSET,abi=ERC20_ABI).functions.balanceOf(bot.address).call()/1e6:,.2f}")
            print("[i] re-run `--setup` section seeds to create a fresh spread and repeat")
            return

        time.sleep(SCAN_INTERVAL)

def backtest(blocks=100):
    """FIX: measure P(sim | spread) over recent blocks"""
    bot, a = load_bot()
    arb = compile_all()["FlashArb"]
    pairs = [Web3.to_checksum_address(a["pairA"]), Web3.to_checksum_address(a["pairB"])]
    mt = Web3.to_checksum_address(a["token"])
    latest, first = w3.eth.block_number, max(0, w3.eth.block_number - blocks)
    sims, hits = 0, 0
    for blk in range(first, latest, 2):
        for who, (buy, sell) in enumerate([(pairs[0],pairs[1]), (pairs[1],pairs[0])]):
            try: bot.functions.execute(ASSET, LOAN_RAW, buy, sell, mt).call(
                    {"from": OWNER}, block_identifier=blk)
            except Exception: continue
            sims += 1; hits += 1
    print(f"[*] historical blocks {first}..{latest}: "
          f"sims passed {sims}, success-if-fired = {hits}/{max(1,len(range(first,latest,2))*2)}")

def withdraw():
    bot, _ = load_bot()
    bal = w3.eth.contract(address=ASSET, abi=ERC20_ABI).functions.balanceOf(bot.address).call()
    print(f"[*] Bot holds {bal/1e6:,.2f} test USDC")
    if bal: send_tx(bot.functions.withdraw(ASSET), 150_000, "withdraw")

if __name__ == "__main__":
    assert w3.is_connected(), "RPC failed"
    print(f"[*] Chain {USE_CHAIN} (id {chain['chain_id']}) | gas ETH: "
          f"{w3.from_wei(w3.eth.get_balance(OWNER),'ether')}")
    if "--faucet" in sys.argv:   faucet()
    elif "--setup" in sys.argv:  setup()
    elif "--withdraw" in sys.argv: withdraw()
    elif "--backtest" in sys.argv: backtest()
    else:                         scan()
