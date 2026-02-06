"""
Ethereal Trade vs Hyperliquid Price Divergence Monitor Bot (Enhanced Version)

This bot monitors price differences between Ethereal Trade and Hyperliquid
and sends Discord notifications when divergence exceeds specified threshold.

Features:
- Environment variable configuration
- Customizable monitoring interval
- Rate limiting protection
- Error recovery
- Detailed logging
"""

import asyncio
import aiohttp
import discord
from discord.ext import commands, tasks
from datetime import datetime
import json
import logging
import os
from typing import Dict, List, Optional
from dataclasses import dataclass
from dotenv import load_dotenv

# Load environment variables
load_dotenv()

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=[
        logging.FileHandler('price_monitor.log'),
        logging.StreamHandler()
    ]
)
logger = logging.getLogger(__name__)

@dataclass
class PriceData:
    """Price data structure"""
    symbol: str
    ethereal_mid: Optional[float]
    hyperliquid_mid: Optional[float]
    divergence_pct: Optional[float]
    timestamp: datetime

class PriceMonitorBot(commands.Bot):
    """Discord bot for monitoring price divergence"""
    
    def __init__(self, divergence_threshold: float = 1.0, monitor_interval: int = 30):
        intents = discord.Intents.default()
        intents.message_content = True
        super().__init__(command_prefix='!', intents=intents)
        
        self.divergence_threshold = divergence_threshold
        self.threshold_overrides: Dict[str, float] = {}
        self.monitor_interval = monitor_interval
        self.ethereal_api = "https://api.ethereal.trade"
        self.hyperliquid_api = "https://api.hyperliquid.xyz"
        self.channel_id = None
        self.session: Optional[aiohttp.ClientSession] = None
        
        # Cache for product mappings
        self.ethereal_products: Dict = {}
        self.hyperliquid_products: Dict = {}
        self.symbol_mapping: Dict = {}
        
        # Alert tracking to avoid spam
        self.last_alert_time: Dict[str, datetime] = {}
        self.alert_cooldown = 300  # 5 minutes cooldown per pair
    
    def get_threshold(self, symbol: str) -> float:
        """指定されたシンボルの閾値を返す（個別設定があればそれを優先、なければ全体設定）"""
        return self.threshold_overrides.get(symbol, self.divergence_threshold)
        
    async def setup_hook(self):
        """Initialize the bot"""
        self.session = aiohttp.ClientSession()
        await self.load_product_mappings()
        
    async def close(self):
        """Clean up resources"""
        if self.session:
            await self.session.close()
        await super().close()
        
    async def load_product_mappings(self):
        """Load product information from both exchanges"""
        logger.info("Loading product mappings...")
        try:
            # Get Ethereal products
            async with self.session.get(f"{self.ethereal_api}/v1/product") as resp:
                if resp.status == 200:
                    data = await resp.json()
                    for product in data.get('data', []):
                        ticker = product.get('ticker', '')
                        # Remove -USD suffix to get base symbol
                        symbol = ticker.replace('-USD', '').replace('-USDC', '').replace('USD', '').replace('USDC', '')
                        self.ethereal_products[symbol] = product
                        logger.debug(f"Loaded Ethereal product: {symbol}")
            
            logger.info(f"Loaded {len(self.ethereal_products)} Ethereal products")
            
            # Get Hyperliquid metadata
            async with self.session.post(
                f"{self.hyperliquid_api}/info",
                json={"type": "meta"}
            ) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    for idx, asset in enumerate(data.get('universe', [])):
                        symbol = asset.get('name', '')
                        self.hyperliquid_products[symbol] = {
                            'index': idx,
                            'name': symbol,
                            'szDecimals': asset.get('szDecimals', 0)
                        }
                        logger.debug(f"Loaded Hyperliquid product: {symbol}")
            
            logger.info(f"Loaded {len(self.hyperliquid_products)} Hyperliquid products")
            
            # Create symbol mapping (common symbols between both exchanges)
            self.create_symbol_mapping()
            logger.info(f"Found {len(self.symbol_mapping)} common trading pairs")
            
        except Exception as e:
            logger.error(f"Error loading product mappings: {e}", exc_info=True)
    
    def create_symbol_mapping(self):
        """Create mapping between Ethereal and Hyperliquid symbols"""
        ethereal_symbols = set(self.ethereal_products.keys())
        hyperliquid_symbols = set(self.hyperliquid_products.keys())
        
        # Find common symbols
        common_symbols = ethereal_symbols & hyperliquid_symbols
        
        for symbol in common_symbols:
            self.symbol_mapping[symbol] = {
                'ethereal': self.ethereal_products[symbol],
                'hyperliquid': self.hyperliquid_products[symbol]
            }
        
        logger.info(f"Common symbols: {', '.join(sorted(common_symbols))}")
    
    async def get_ethereal_price(self, product_id: str) -> Optional[float]:
        """Get mid price from Ethereal Trade (Corrected Keys)"""
        headers = {"User-Agent": "PriceMonitorBot/1.0"}
        try:
            async with self.session.get(
                f"{self.ethereal_api}/v1/product/market-price",
                params={"productIds": product_id},
                headers=headers
            ) as resp:
                if resp.status != 200:
                    logger.error(f"Ethereal API Error: Status {resp.status} for ID {product_id}")
                    return None
                
                data = await resp.json()
                
                if data.get('data'):
                    price_data = data['data'][0]
                    
                    # 修正箇所: キー名に 'Price' を追加
                    bid = float(price_data.get('bestBidPrice', 0)) 
                    ask = float(price_data.get('bestAskPrice', 0))
                    
                    if bid > 0 and ask > 0:
                        return (bid + ask) / 2
                else:
                    logger.warning(f"Ethereal data empty for {product_id}")
                    
        except Exception as e:
            logger.error(f"Error getting Ethereal price for {product_id}: {e}")
        return None

    async def get_hyperliquid_price(self, coin: str) -> Optional[float]:
        """Get mid price from Hyperliquid with detailed debug logging"""
        headers = {"User-Agent": "PriceMonitorBot/1.0", "Content-Type": "application/json"}
        try:
            async with self.session.post(
                f"{self.hyperliquid_api}/info",
                json={"type": "l2Book", "coin": coin},
                headers=headers
            ) as resp:
                if resp.status != 200:
                    logger.error(f"Hyperliquid API Error: Status {resp.status} for {coin}")
                    return None

                data = await resp.json()
                levels = data.get('levels', [])
                if len(levels) >= 2:
                    bids = levels[0]
                    asks = levels[1]
                    if bids and asks:
                        best_bid = float(bids[0]['px']) # 注意: Hyperliquidの形式によっては[0]['px'] または [0][0]の場合があります
                        best_ask = float(asks[0]['px'])
                        return (best_bid + best_ask) / 2
                else:
                    logger.warning(f"Hyperliquid levels empty for {coin}")

        except Exception as e:
            # Hyperliquidのデータ構造が想定と違う場合(TypeErrorなど)をキャッチ
            logger.error(f"Error getting Hyperliquid price for {coin}: {e}")
        return None
    
    def should_send_alert(self, symbol: str) -> bool:
        """Check if we should send alert based on cooldown"""
        if symbol not in self.last_alert_time:
            return True
        
        time_since_last = (datetime.now() - self.last_alert_time[symbol]).total_seconds()
        return time_since_last >= self.alert_cooldown
    
    async def check_price_divergence(self) -> List[PriceData]:
        """Check price divergence for all trading pairs"""
        divergent_pairs = []
        
        for symbol, mapping in self.symbol_mapping.items():
            try:
                # Get prices from both exchanges
                ethereal_product_id = mapping['ethereal'].get('id')
                ethereal_price = await self.get_ethereal_price(ethereal_product_id)
                hyperliquid_price = await self.get_hyperliquid_price(symbol)
                
                if ethereal_price and hyperliquid_price:
                    # Calculate divergence percentage
                    divergence = abs(ethereal_price - hyperliquid_price) / hyperliquid_price * 100

                    # ▼ 個別の閾値を取得して判定
                    target_threshold = self.get_threshold(symbol)
                    
                    if divergence >= target_threshold:
                        price_data = PriceData(
                            symbol=symbol,
                            ethereal_mid=ethereal_price,
                            hyperliquid_mid=hyperliquid_price,
                            divergence_pct=divergence,
                            timestamp=datetime.now()
                        )
                        divergent_pairs.append(price_data)
                        logger.info(f"Divergence detected: {symbol} - {divergence:.2f}% "
                                  f"(Ethereal: ${ethereal_price:.4f}, Hyperliquid: ${hyperliquid_price:.4f})")
                
                # Small delay to avoid rate limiting
                await asyncio.sleep(0.1)
                
            except Exception as e:
                logger.error(f"Error checking {symbol}: {e}")
        
        return divergent_pairs
    
    async def send_alert(self, price_data: PriceData):
        """Send Discord alert for price divergence"""
        if not self.channel_id:
            logger.warning("No channel ID set, cannot send alert")
            return
        
        # Check cooldown
        if not self.should_send_alert(price_data.symbol):
            logger.debug(f"Skipping alert for {price_data.symbol} (cooldown)")
            return
        
        channel = self.get_channel(self.channel_id)
        if not channel:
            logger.error(f"Channel {self.channel_id} not found")
            return
        
        # Create embed message
        embed = discord.Embed(
            title=f"⚠️ Price Divergence Alert: {price_data.symbol}",
            color=discord.Color.orange(),
            timestamp=price_data.timestamp
        )
        
        embed.add_field(
            name="Ethereal Trade",
            value=f"${price_data.ethereal_mid:,.4f}",
            inline=True
        )
        
        embed.add_field(
            name="Hyperliquid",
            value=f"${price_data.hyperliquid_mid:,.4f}",
            inline=True
        )
        
        embed.add_field(
            name="Divergence",
            value=f"**{price_data.divergence_pct:.2f}%**",
            inline=True
        )
        
        # Add price difference
        price_diff = abs(price_data.ethereal_mid - price_data.hyperliquid_mid)
        higher_exchange = "Ethereal" if price_data.ethereal_mid > price_data.hyperliquid_mid else "Hyperliquid"
        
        embed.add_field(
            name="Price Difference",
            value=f"${price_diff:,.4f} ({higher_exchange} higher)",
            inline=False
        )
        
        # Add links
        embed.add_field(
            name="Quick Links",
            value=f"[Ethereal Trade](https://app.ethereal.trade/) | [Hyperliquid](https://app.hyperliquid.xyz/trade/{price_data.symbol})",
            inline=False
        )
        
        embed.set_footer(text="Price Monitor Bot • Next check in {}s".format(self.monitor_interval))
        
        try:
            await channel.send(embed=embed)
            self.last_alert_time[price_data.symbol] = datetime.now()
            logger.info(f"Alert sent for {price_data.symbol}")
        except Exception as e:
            logger.error(f"Error sending alert: {e}")
    
    @tasks.loop(seconds=30)
    async def monitor_prices(self):
        """Main monitoring loop"""
        try:
            divergent_pairs = await self.check_price_divergence()
            
            for price_data in divergent_pairs:
                await self.send_alert(price_data)
            
            if divergent_pairs:
                logger.info(f"Monitoring cycle complete: {len(divergent_pairs)} divergent pairs")
            else:
                logger.debug("Monitoring cycle complete: no divergent pairs")
            
        except Exception as e:
            logger.error(f"Error in monitoring loop: {e}", exc_info=True)
    
    @monitor_prices.before_loop
    async def before_monitor(self):
        """Wait for bot to be ready before starting monitor"""
        await self.wait_until_ready()
        logger.info(f"Starting price monitoring with {self.monitor_interval}s interval...")
    
    def update_monitor_interval(self, interval: int):
        """Update monitoring interval"""
        self.monitor_interval = interval
        if self.monitor_prices.is_running():
            self.monitor_prices.change_interval(seconds=interval)


# Initialize bot
divergence_threshold = float(os.getenv('DIVERGENCE_THRESHOLD', '1.0'))
monitor_interval = int(os.getenv('MONITOR_INTERVAL', '30'))
bot = PriceMonitorBot(divergence_threshold=divergence_threshold, monitor_interval=monitor_interval)

@bot.event
async def on_ready():
    """Called when bot is ready"""
    logger.info(f'{bot.user} has connected to Discord!')
    logger.info(f'Monitoring {len(bot.symbol_mapping)} trading pairs')
    logger.info(f'Divergence threshold: {bot.divergence_threshold}%')
    logger.info(f'Monitor interval: {bot.monitor_interval}s')

@bot.command(name='start')
async def start_monitoring(ctx):
    """Start price monitoring in this channel"""
    bot.channel_id = ctx.channel.id
    if not bot.monitor_prices.is_running():
        bot.monitor_prices.start()
        embed = discord.Embed(
            title="✅ Price Monitoring Started",
            color=discord.Color.green()
        )
        embed.add_field(name="Channel", value=ctx.channel.mention, inline=True)
        embed.add_field(name="Threshold", value=f"{bot.divergence_threshold}%", inline=True)
        embed.add_field(name="Interval", value=f"{bot.monitor_interval}s", inline=True)
        embed.add_field(name="Trading Pairs", value=str(len(bot.symbol_mapping)), inline=True)
        await ctx.send(embed=embed)
    else:
        await ctx.send("⚠️ Monitoring is already running!")

@bot.command(name='stop')
async def stop_monitoring(ctx):
    """Stop price monitoring"""
    if bot.monitor_prices.is_running():
        bot.monitor_prices.stop()
        await ctx.send("⏹️ Price monitoring stopped!")
    else:
        await ctx.send("⚠️ Monitoring is not running!")

@bot.command(name='threshold')
async def set_threshold(ctx, threshold: float):
    """Set divergence threshold percentage"""
    if threshold <= 0:
        await ctx.send("❌ Threshold must be greater than 0!")
        return
    
    bot.divergence_threshold = threshold
    await ctx.send(f"✅ Divergence threshold set to **{threshold}%**")
    logger.info(f"Threshold updated to {threshold}% by {ctx.author}")

@bot.command(name='interval')
async def set_interval(ctx, interval: int):
    """Set monitoring interval in seconds"""
    if interval < 10:
        await ctx.send("❌ Interval must be at least 10 seconds!")
        return
    
    bot.update_monitor_interval(interval)
    await ctx.send(f"✅ Monitoring interval set to **{interval} seconds**")
    logger.info(f"Interval updated to {interval}s by {ctx.author}")

@bot.command(name='status')
async def check_status(ctx):
    """Check bot status"""
    embed = discord.Embed(
        title="📊 Bot Status",
        color=discord.Color.blue()
    )
    
    embed.add_field(
        name="Monitoring",
        value="✅ Running" if bot.monitor_prices.is_running() else "⏹️ Stopped",
        inline=True
    )
    embed.add_field(
        name="Threshold",
        value=f"{bot.divergence_threshold}%",
        inline=True
    )
    embed.add_field(
        name="Interval",
        value=f"{bot.monitor_interval}s",
        inline=True
    )
    embed.add_field(
        name="Trading Pairs",
        value=str(len(bot.symbol_mapping)),
        inline=True
    )
    embed.add_field(
        name="Channel",
        value=f"<#{bot.channel_id}>" if bot.channel_id else "Not set",
        inline=True
    )
    embed.add_field(
        name="Alert Cooldown",
        value=f"{bot.alert_cooldown}s",
        inline=True
    )
    
    await ctx.send(embed=embed)

@bot.command(name='pairs')
async def list_pairs(ctx, page: int = 1):
    """List all monitored trading pairs (paginated)"""
    if not bot.symbol_mapping:
        await ctx.send("No trading pairs found!")
        return
    
    pairs = sorted(bot.symbol_mapping.keys())
    per_page = 20
    total_pages = (len(pairs) + per_page - 1) // per_page
    
    if page < 1 or page > total_pages:
        await ctx.send(f"❌ Page must be between 1 and {total_pages}")
        return
    
    start = (page - 1) * per_page
    end = start + per_page
    page_pairs = pairs[start:end]
    
    embed = discord.Embed(
        title=f"📋 Monitored Trading Pairs (Page {page}/{total_pages})",
        description=", ".join(page_pairs),
        color=discord.Color.blue()
    )
    embed.set_footer(text=f"Total: {len(pairs)} pairs | Use !pairs <page> to see other pages")
    
    await ctx.send(embed=embed)

@bot.command(name='check')
async def manual_check(ctx, symbol: str = None):
    """
    価格チェックコマンド
    !check all : 全通貨をテーブル形式で表示
    !check BTC : 特定通貨のみ詳細表示
    """
    # --- ケース1: !check all (全一覧表示) ---
    if symbol and symbol.lower() == 'all':
        status_msg = await ctx.send("⏳ 全ペアの価格を取得中... (これには数秒かかります)")
        
        results = []
        # 全ペアをループしてデータ取得
        for s, mapping in bot.symbol_mapping.items():
            eth_id = mapping['ethereal'].get('id')
            # APIレート制限を考慮して少し待機しながら取得
            eth_price = await bot.get_ethereal_price(eth_id)
            hl_price = await bot.get_hyperliquid_price(s)
            
            if eth_price and hl_price:
                diff_pct = abs(eth_price - hl_price) / hl_price * 100
                threshold = bot.get_threshold(s)
                is_alert = "⚠️" if diff_pct >= threshold else "  "
                
                results.append({
                    "symbol": s,
                    "eth": eth_price,
                    "hl": hl_price,
                    "diff": diff_pct,
                    "alert": is_alert
                })
            await asyncio.sleep(0.1) # サーバー負荷軽減

        if not results:
            await status_msg.edit(content="❌ 価格データの取得に失敗しました。")
            return

        # 乖離率が高い順にソート
        results.sort(key=lambda x: x['diff'], reverse=True)

        # テーブル作成 (Markdownのコードブロックを使用)
        # Discordの文字数制限(2000文字)対策として分割送信
        header = f"{'ALERT':^3}| {'PAIR':<6} | {'ETHEREAL':>10} | {'HYPERLIQUID':>11} | {'DIFF(%)':>7}"
        separator = "-" * len(header)
        
        messages = []
        current_msg = "```prolog\n" + header + "\n" + separator + "\n"
        
        for r in results:
            # 数字のフォーマット調整
            eth_str = f"{r['eth']:.4g}" # 桁数に合わせて調整
            hl_str = f"{r['hl']:.4g}"
            
            line = f"{r['alert']:^3}| {r['symbol']:<6} | {eth_str:>10} | {hl_str:>11} | {r['diff']:>6.2f}%\n"
            
            if len(current_msg) + len(line) > 1900: # 余裕を持って1900文字で切る
                current_msg += "```"
                messages.append(current_msg)
                current_msg = "```prolog\n" + header + "\n" + separator + "\n" + line
            else:
                current_msg += line
        
        current_msg += "```"
        messages.append(current_msg)

        # 古いメッセージを削除して結果を送信
        await status_msg.delete()
        for msg in messages:
            await ctx.send(msg)
        return

    # --- ケース2: 単一通貨チェック (既存のロジック + 個別閾値表示) ---
    if symbol:
        symbol = symbol.upper()
        if symbol not in bot.symbol_mapping:
            await ctx.send(f"❌ Symbol **{symbol}** not found!")
            return
        
        mapping = bot.symbol_mapping[symbol]
        ethereal_product_id = mapping['ethereal'].get('id')
        
        await ctx.send(f"🔍 Fetching prices for **{symbol}**...")
        
        ethereal_price = await bot.get_ethereal_price(ethereal_product_id)
        hyperliquid_price = await bot.get_hyperliquid_price(symbol)
        
        if ethereal_price and hyperliquid_price:
            divergence = abs(ethereal_price - hyperliquid_price) / hyperliquid_price * 100
            price_diff = abs(ethereal_price - hyperliquid_price)
            higher_exchange = "Ethereal" if ethereal_price > hyperliquid_price else "Hyperliquid"
            
            # ▼ 現在適用されている閾値を取得
            current_threshold = bot.get_threshold(symbol)
            is_alert = divergence >= current_threshold
            color = discord.Color.red() if is_alert else discord.Color.green()
            
            embed = discord.Embed(title=f"📊 Price Check: {symbol}", color=color, timestamp=datetime.now())
            embed.add_field(name="Ethereal", value=f"${ethereal_price:,.4f}", inline=True)
            embed.add_field(name="Hyperliquid", value=f"${hyperliquid_price:,.4f}", inline=True)
            embed.add_field(name="Divergence", value=f"**{divergence:.2f}%**", inline=True)
            embed.add_field(name="Price Diff", value=f"${price_diff:,.4f} ({higher_exchange})", inline=False)
            
            # 閾値情報の表示を追加
            status_text = "✅ Normal"
            if is_alert:
                status_text = f"⚠️ Alert (Threshold: {current_threshold}%)"
            embed.add_field(name="Status", value=status_text, inline=False)
            
            await ctx.send(embed=embed)
        else:
            await ctx.send(f"❌ Could not fetch prices for **{symbol}**")
    else:
        # 引数なしの場合はヘルプを表示
        await ctx.send("ℹ️ 使用法: `!check all` (一覧) または `!check BTC` (個別)")

@bot.command(name='reload')
@commands.has_permissions(administrator=True)
async def reload_mappings(ctx):
    """Reload product mappings from exchanges (Admin only)"""
    await ctx.send("🔄 Reloading product mappings...")
    await bot.load_product_mappings()
    await ctx.send(f"✅ Reloaded! Now monitoring {len(bot.symbol_mapping)} pairs.")

@bot.command(name='info')
async def show_help(ctx):
    """Show Info message"""
    embed = discord.Embed(
        title="🤖 Price Monitor Bot - Info",
        description="Monitor price divergence between Ethereal Trade and Hyperliquid",
        color=discord.Color.blue()
    )
    
    embed.add_field(
        name="📊 Monitoring Commands",
        value="""
`!start` - Start monitoring in this channel
`!stop` - Stop monitoring
`!status` - Check bot status
`!reload` - Reload product mappings (Admin)
        """,
        inline=False
    )
    
    embed.add_field(
        name="⚙️ Configuration Commands",
        value="""
`!threshold <percent>` - Set divergence threshold
`!interval <seconds>` - Set monitoring interval
        """,
        inline=False
    )
    
    embed.add_field(
        name="🔍 Information Commands",
        value="""
`!pairs [page]` - List monitored pairs
`!check [symbol]` - Check current prices
`!info` - Show this help message
        """,
        inline=False
    )
    
    embed.add_field(
        name="📝 Examples",
        value="""
```
!threshold 2.0
!interval 60
!start
!check BTC
```
        """,
        inline=False
    )
    
    embed.set_footer(text="Made with ❤️ for crypto traders")
    
    await ctx.send(embed=embed)

@bot.command(name='set')
async def set_pair_threshold(ctx, symbol: str, threshold: float):
    """特定のペアの閾値を個別に設定する (例: !set BTC 0.5)"""
    symbol = symbol.upper()
    if symbol not in bot.symbol_mapping:
        await ctx.send(f"❌ シンボル **{symbol}** は監視対象ではありません。")
        return
    
    if threshold <= 0:
        await ctx.send("❌ 閾値は 0 より大きい必要があります。")
        return

    bot.threshold_overrides[symbol] = threshold
    await ctx.send(f"✅ **{symbol}** の監視閾値を **{threshold}%** に設定しました。（全体設定: {bot.divergence_threshold}%）")

@bot.command(name='reset')
async def reset_pair_threshold(ctx, symbol: str):
    """特定のペアの閾値設定を解除し、全体設定に戻す"""
    symbol = symbol.upper()
    if symbol in bot.threshold_overrides:
        del bot.threshold_overrides[symbol]
        await ctx.send(f"🔄 **{symbol}** の個別設定を解除しました。現在の全体設定 (**{bot.divergence_threshold}%**) が適用されます。")
    else:
        await ctx.send(f"ℹ️ **{symbol}** に個別設定はされていません。")

@bot.command(name='thresholds')
async def show_thresholds(ctx):
    """現在設定されている個別の閾値一覧を表示"""
    if not bot.threshold_overrides:
        await ctx.send(f"📋 個別設定されたペアはありません。全てのペアで **{bot.divergence_threshold}%** が適用されています。")
        return

    embed = discord.Embed(title="⚙️ 個別閾値設定リスト", color=discord.Color.blue())
    description = ""
    for symbol, val in bot.threshold_overrides.items():
        description += f"**{symbol}**: {val}%\n"
    
    embed.description = description
    embed.set_footer(text=f"その他のペア: {bot.divergence_threshold}%")
    await ctx.send(embed=embed)

if __name__ == "__main__":
    token = os.getenv('DISCORD_BOT_TOKEN')
    
    if not token:
        logger.error("DISCORD_BOT_TOKEN not found in environment variables!")
        logger.error("Please create a .env file with your Discord bot token")
        exit(1)
    
    try:
        logger.info("Starting bot...")
        bot.run(token)
    except discord.errors.LoginFailure:
        logger.error("Invalid Discord bot token!")
    except Exception as e:
        logger.error(f"Error running bot: {e}", exc_info=True)