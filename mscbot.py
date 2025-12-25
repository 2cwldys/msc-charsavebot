import discord
from discord.ext import commands, tasks
import json
import shutil
import os
from pathlib import Path
import asyncio
import subprocess
import psutil
from datetime import datetime, timedelta
import ctypes
from ctypes import wintypes

# Load configuration
with open('config.json', 'r') as f:
    config = json.load(f)

# Bot setup
intents = discord.Intents.default()
intents.message_content = True
bot = commands.Bot(command_prefix='!', intents=intents, help_command=None)

# Global variables
restart_failure_count = 0
max_restart_attempts = 5
restart_scheduled_time = None
restart_warnings_sent = set()
restart_countdown_active = False
last_restart_message = None

@bot.event
async def on_ready():
    global restart_scheduled_time

    print(f'Logged in as {bot.user.name}!')

    # Start automated backups if enabled
    if config.get('autoBackups', False):
        auto_backup_task.change_interval(seconds=config.get('backupIntervalSeconds', 3600))
        auto_backup_task.start()
        print(f'Automated backups enabled: Every {config.get("backupIntervalSeconds", 3600)} seconds')

    # Start auto-restart if enabled (handles both crash detection AND scheduled restarts)
    if config.get('autoRestart', False):
        auto_restart_task.change_interval(seconds=config.get('restartCheckIntervalSeconds', 60))
        auto_restart_task.start()
        print(f'Auto-restart enabled: Checking every {config.get("restartCheckIntervalSeconds", 60)} seconds')

        # Initialize scheduled restart time and start the task
        restart_scheduled_time = datetime.now() + timedelta(hours=8)
        scheduled_restart_task.start()
        print(f'Scheduled restarts enabled: Next restart at {restart_scheduled_time}')

@bot.command(name='backup')
async def backup(ctx, steam_id: str = None):
    # Check if user has the required role
    required_role = discord.utils.get(ctx.guild.roles, id=int(config['requiredRoleId']))
    if required_role not in ctx.author.roles:
        await ctx.send('You do not have permission to use this command.')
        return

    await perform_backup(ctx.channel, steam_id, is_manual=True)

@bot.command(name='restart')
async def manual_restart(ctx):
    """Manually trigger server restart with countdown"""
    required_role = discord.utils.get(ctx.guild.roles, id=int(config['requiredRoleId']))
    if required_role not in ctx.author.roles:
        await ctx.send('You do not have permission to use this command.')
        return

    # Initial embed
    embed = discord.Embed(
        title='🔄 Manual Restart Initiated',
        description='5-minute countdown started',
        color=0x0099FF
    )
    embed.timestamp = discord.utils.utcnow()
    await ctx.send(embed=embed)

    # Send countdown warnings
    countdowns = [(300, "5 MINUTES"), (180, "3 MINUTES"), (120, "2 MINUTES"),
                  (60, "1 MINUTE"), (30, "30 SECONDS")]

    for i, (seconds, label) in enumerate(countdowns):
        # Send the message FIRST
        message = f"MANUAL SERVER RESTART IN {label}"
        send_server_message(message)  # In-game console

        # THEN sleep until next warning
        if i < len(countdowns) - 1:
            next_seconds = countdowns[i + 1][0]
            sleep_time = seconds - next_seconds
        else:
            sleep_time = seconds

        await asyncio.sleep(sleep_time)

    # Final restart
    kill_server_process()

    # Reset the 8-hour scheduled restart timer
    global restart_scheduled_time, restart_warnings_sent
    if config.get('autoRestart', False):
        restart_scheduled_time = datetime.now() + timedelta(hours=8)
        restart_warnings_sent.clear()
        print(f'Manual restart completed. Next scheduled restart at {restart_scheduled_time}')

    # Final embed
    embed = discord.Embed(
        title='✅ Server Restarted',
        description='Process killed, auto-restart will bring it back',
        color=0x00FF00
    )
    embed.timestamp = discord.utils.utcnow()
    await ctx.send(embed=embed)

@bot.command(name='status')
async def restart_status(ctx):
    """Show next scheduled restart time"""
    required_role = discord.utils.get(ctx.guild.roles, id=int(config['requiredRoleId']))
    if required_role not in ctx.author.roles:
        await ctx.send('You do not have permission to use this command.')
        return

    if not config.get('autoRestart', False):
        await ctx.send('⚠️ Scheduled restarts are currently **disabled**')
        return

    if restart_scheduled_time is None:
        await ctx.send('⚠️ No restart currently scheduled')
        return

    time_remaining = restart_scheduled_time - datetime.now()
    hours = int(time_remaining.total_seconds() // 3600)
    minutes = int((time_remaining.total_seconds() % 3600) // 60)

    embed = discord.Embed(
        title="⏰ Scheduled Restart Status",
        color=0x0099FF
    )
    embed.add_field(name="Next Restart", value=restart_scheduled_time.strftime("%Y-%m-%d %H:%M:%S"), inline=False)
    embed.add_field(name="Time Remaining", value=f"{hours}h {minutes}m", inline=False)
    embed.timestamp = discord.utils.utcnow()

    await ctx.send(embed=embed)

@bot.command(name='help')
async def help_command(ctx):
    """Display all available bot commands with detailed descriptions"""

    embed = discord.Embed(
        title="🤖 MSC Bot Commands",
        description="Comprehensive command list for backup, restart, and server management",
        color=0x00FF00
    )

    # Backup Commands
    embed.add_field(
        name="!backup",
        value="**Usage:** `!backup` or `!backup STEAM_0:1:12345`\n"
              "Backs up all server files or specific Steam ID files to the configured destination.\n"
              "Progress updates are sent as a reply in the current channel.",
        inline=False
    )

    # Restart Commands
    embed.add_field(
        name="!restart",
        value="**Usage:** `!restart`\n"
              "Manually triggers an immediate server restart with a 5-minute countdown.\n"
              "Countdown messages are sent as replies in this channel and to the in-game server.",
        inline=False
    )

    embed.add_field(
        name="!status",
        value="**Usage:** `!status`\n"
              "Shows when the next scheduled server restart will occur and time remaining.",
        inline=False
    )

    # Help
    embed.add_field(
        name="!help",
        value="**Usage:** `!help`\n"
              "Displays this help message with all available commands.",
        inline=False
    )

    # Footer with additional info
    embed.set_footer(text="All commands require the configured role permission | Bot v1.0")
    embed.timestamp = discord.utils.utcnow()

    await ctx.send(embed=embed)

async def perform_backup(channel, steam_id=None, is_manual=False):
    """Performs the actual backup operation"""
    source_path = config['serverSavePath']
    dest_path = config['backupDestinationPath']

    # Extract numeric portion from Steam ID if provided
    steam_id_filter = None
    if steam_id:
        # Extract just the number from STEAM_0:1:33635060 -> 33635060
        parts = steam_id.split(':')
        if len(parts) == 3:
            steam_id_filter = parts[2]
        else:
            steam_id_filter = steam_id

    # Create initial embed
    embed = discord.Embed(
        title='🔄 Backup Process',
        description=f'Starting backup process{"for Steam ID: " + steam_id if steam_id else ""}...',
        color=0x0099FF
    )
    embed.add_field(name='Step 1', value='⏳ Copying server save files...', inline=False)
    embed.add_field(name='Step 2', value='⏸️ Pending', inline=False)
    embed.add_field(name='Step 3', value='⏸️ Pending', inline=False)
    embed.timestamp = discord.utils.utcnow()

    message = await channel.send(embed=embed)

    try:
        # Step 1: Copy the server save files
        os.makedirs(dest_path, exist_ok=True)

        if steam_id_filter:
            # Copy only files matching the Steam ID
            copied_files = 0

            for root, dirs, files in os.walk(source_path):
                for file in files:
                    if steam_id_filter in file:
                        source_file = os.path.join(root, file)
                        relative_path = os.path.relpath(source_file, source_path)
                        dest_file = os.path.join(dest_path, relative_path)

                        # Create subdirectories if needed
                        os.makedirs(os.path.dirname(dest_file), exist_ok=True)
                        shutil.copy2(source_file, dest_file)
                        copied_files += 1

            if copied_files == 0:
                embed.color = 0xFF0000
                embed.description = f'❌ **No files found matching Steam ID: {steam_id}**'
                await message.edit(embed=embed)
                return

            # Simple success message for Steam ID backups (no verification)
            embed.clear_fields()
            embed.color = 0x00FF00
            embed.title = '✅ Backup Completed!'
            embed.description = f'Successfully backed up characters for STEAMID {steam_id_filter}'

            # Send in-game message if manual backup
            if is_manual:
                send_server_message(f'CHARACTERS FOR STEAMID {steam_id_filter} ARE NOW BACKED UP')

        else:
            # Copy all files
            for root, dirs, files in os.walk(source_path):
                for file in files:
                    source_file = os.path.join(root, file)
                    relative_path = os.path.relpath(source_file, source_path)
                    dest_file = os.path.join(dest_path, relative_path)

                    # Create subdirectories if needed
                    os.makedirs(os.path.dirname(dest_file), exist_ok=True)
                    shutil.copy2(source_file, dest_file)

            embed.set_field_at(0, name='Step 1', value='✅ Server save files copied successfully!', inline=False)

            embed.set_field_at(1, name='Step 2', value='⏳ Pasting to destination...', inline=False)
            await message.edit(embed=embed)

            # Step 2 is already done (copy does both)
            embed.set_field_at(1, name='Step 2', value=f'✅ Files pasted to {dest_path}!', inline=False)
            embed.set_field_at(2, name='Step 3', value='⏳ Verifying file integrity...', inline=False)
            await message.edit(embed=embed)

            # Step 3: Verify both directories have the same content (only for full backups)
            verification = verify_directories(source_path, dest_path, steam_id_filter=None)

            if verification['success']:
                # Clear all fields and show simple success message
                embed.clear_fields()
                embed.color = 0x00FF00
                # Different title for manual vs automatic backups
                if is_manual:
                    embed.title = '✅ Backup Completed!'
                    send_server_message('CHARACTERS ARE NOW BACKED UP')
                else:
                    embed.title = '✅ Automatic Backup Completed!'
                embed.description = 'All files have been successfully backed up and verified.'
            else:
                embed.set_field_at(2, name='Step 3', value=f"⚠️ Verification failed: {verification['error']}", inline=False)
                embed.color = 0xFFFF00
                embed.description = '⚠️ **Backup completed with warnings**'

        await message.edit(embed=embed)

    except Exception as e:
        print(f'Backup error: {e}')
        embed.color = 0xFF0000
        embed.description = '❌ **Backup failed!**'
        embed.add_field(name='Error', value=str(e), inline=False)
        await message.edit(embed=embed)

@tasks.loop(seconds=3600)
async def auto_backup_task():
    """Automated backup task that runs on a schedule"""
    channel_id = config.get('notificationChannelId')
    if not channel_id:
        print('No notification channel configured for automated backups.')
        return

    channel = bot.get_channel(int(channel_id))
    if not channel:
        print(f'Notification channel not found: {channel_id}')
        return

    print(f'Running automated backup...')
    await perform_backup(channel)

@auto_backup_task.before_loop
async def before_auto_backup():
    """Wait for the bot to be ready and for the full interval before first backup"""
    await bot.wait_until_ready()
    # Get the interval that was actually set when the task started
    interval = auto_backup_task.seconds
    print(f'Waiting {interval} seconds before first automated backup...')
    await asyncio.sleep(interval)

@tasks.loop(seconds=60)
async def auto_restart_task():
    """Check if hlds.exe is running and restart if needed"""
    global restart_failure_count, last_restart_message, restart_scheduled_time, restart_warnings_sent

    # Check if process is running
    if is_process_running('hlds.exe'):
        # Process is running, check if we just recovered from a failure
        if restart_failure_count > 0:
            # Update the existing embed instead of sending a new one
            embed = discord.Embed(
                title='✅ Server Running',
                description=f'hlds.exe is now running successfully after {restart_failure_count} attempt(s).',
                color=0x00FF00
            )
            embed.add_field(name='Attempt', value=f'{restart_failure_count}/{max_restart_attempts}', inline=True)
            embed.add_field(name='Status', value='✅ Server confirmed running', inline=True)
            embed.timestamp = discord.utils.utcnow()

            if last_restart_message:
                try:
                    await last_restart_message.edit(embed=embed)
                except:
                    await send_notification_embed(embed)
            else:
                await send_notification_embed(embed)

            # Reset the 8-hour scheduled restart timer
            if config.get('autoRestart', False):
                restart_scheduled_time = datetime.now() + timedelta(hours=8)
                restart_warnings_sent.clear()
                print(f'Auto-restart completed. Next scheduled restart at {restart_scheduled_time}')

            restart_failure_count = 0
            last_restart_message = None
            print('hlds.exe is now running. Reset failure count.')
        return

    # Process is not running
    print('hlds.exe is not running. Attempting to restart...')

    if restart_failure_count >= max_restart_attempts:
        print(f'Max restart attempts ({max_restart_attempts}) reached. Stopping auto-restart.')
        embed = discord.Embed(
            title='🛑 Auto-Restart Disabled',
            description=f'Failed to start hlds.exe after {max_restart_attempts} attempts.',
            color=0xFF0000
        )
        embed.timestamp = discord.utils.utcnow()
        await send_notification_embed(embed)
        auto_restart_task.stop()
        return

    # Attempt to start the server
    try:
        start_path = config.get('startServerPath', '')
        if not os.path.exists(start_path):
            print(f'Start file not found: {start_path}')
            embed = discord.Embed(
                title='❌ Server Restart Failed',
                description=f'Start file not found at {start_path}',
                color=0xFF0000
            )
            embed.add_field(name='Attempt', value=f'{restart_failure_count + 1}/{max_restart_attempts}', inline=True)
            embed.timestamp = discord.utils.utcnow()
            await send_notification_embed(embed)
            restart_failure_count += 1
            return

        # Get the directory where the batch file is located
        start_dir = os.path.dirname(os.path.abspath(start_path))
        start_file = os.path.basename(start_path)

        # Start in a new console window with the correct working directory
        subprocess.Popen(
            ['cmd', '/c', 'start', 'cmd', '/k', start_file],
            cwd=start_dir,
            creationflags=subprocess.CREATE_NEW_CONSOLE
        )

        restart_failure_count += 1
        print(f'Started server process (attempt {restart_failure_count}/{max_restart_attempts})')

        embed = discord.Embed(
            title='🔄 Server Restart Initiated',
            description='hlds.exe was not running and has been restarted.',
            color=0x0099FF
        )
        embed.add_field(name='Attempt', value=f'{restart_failure_count}/{max_restart_attempts}', inline=True)
        embed.add_field(name='Status', value='⏳ Waiting for server to start...', inline=True)
        embed.timestamp = discord.utils.utcnow()

        # Store the message so we can edit it later
        last_restart_message = await send_notification_embed_return(embed)

    except Exception as e:
        print(f'Error starting server: {e}')
        restart_failure_count += 1
        embed = discord.Embed(
            title='❌ Server Restart Failed',
            description=f'Error: {str(e)}',
            color=0xFF0000
        )
        embed.add_field(name='Attempt', value=f'{restart_failure_count}/{max_restart_attempts}', inline=True)
        embed.timestamp = discord.utils.utcnow()
        await send_notification_embed(embed)

@tasks.loop(seconds=60)
async def scheduled_restart_task():
    """Check if restart warnings need to be sent or restart needs to happen"""
    global restart_scheduled_time, restart_warnings_sent

    if not config.get('autoRestart', False):
        return

    if restart_scheduled_time is None:
        return

    # Calculate time until restart
    now = datetime.now()
    time_remaining = (restart_scheduled_time - now).total_seconds()

    # Warning schedule in seconds and labels
    warnings = [
        (28800, "8 HOURS"),  # 8 hours
        (25200, "7 HOURS"),  # 7 hours
        (21600, "6 HOURS"),  # 6 hours
        (18000, "5 HOURS"),  # 5 hours
        (14400, "4 HOURS"),  # 4 hours
        (10800, "3 HOURS"),  # 3 hours
        (7200, "2 HOURS"),   # 2 hours
        (3600, "1 HOUR"),    # 1 hour
        (1800, "30 MINUTES"),
        (900, "15 MINUTES"),
        (600, "10 MINUTES"),
        (300, "5 MINUTES")
    ]

    # Send warnings (in-game only via RCON, NO Discord)
    for threshold, label in warnings:
        if time_remaining <= threshold and threshold not in restart_warnings_sent:
            message = f"SERVER RESTART IN {label}"
            send_server_message(message)  # In-game only
            restart_warnings_sent.add(threshold)
            print(f'Sent scheduled restart warning: {message}')

    # Time to restart (NO Discord notification)
    if time_remaining <= 0:
        print('Scheduled restart time reached. Killing server process...')
        kill_server_process()

        # Schedule next restart
        restart_scheduled_time = datetime.now() + timedelta(hours=8)
        restart_warnings_sent.clear()
        print(f'Next scheduled restart: {restart_scheduled_time}')

def is_process_running(process_name):
    """Check if a process is currently running"""
    for proc in psutil.process_iter(['name']):
        try:
            if proc.info['name'].lower() == process_name.lower():
                return True
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            pass
    return False

async def send_notification(message):
    """Send a notification to the configured channel"""
    try:
        channel_id = config.get('notificationChannelId')
        if not channel_id:
            print('No notification channel configured.')
            return

        channel = bot.get_channel(int(channel_id))
        if channel:
            await channel.send(message)
        else:
            print(f'Notification channel not found: {channel_id}')
    except Exception as e:
        print(f'Error sending notification: {e}')

async def send_notification_embed(embed):
    """Send an embed notification to the configured channel"""
    try:
        channel_id = config.get('notificationChannelId')
        if not channel_id:
            print('No notification channel configured.')
            return

        channel = bot.get_channel(int(channel_id))
        if channel:
            await channel.send(embed=embed)
        else:
            print(f'Notification channel not found: {channel_id}')
    except Exception as e:
        print(f'Error sending notification: {e}')

async def send_notification_embed_return(embed):
    """Send an embed notification and return the message object"""
    try:
        channel_id = config.get('notificationChannelId')
        if not channel_id:
            print('No notification channel configured.')
            return None

        channel = bot.get_channel(int(channel_id))
        if channel:
            return await channel.send(embed=embed)
        else:
            print(f'Notification channel not found: {channel_id}')
            return None
    except Exception as e:
        print(f'Error sending notification: {e}')
        return None

def send_server_message(message):
    """Send a 'say' command directly to the hlds.exe console window"""
    try:
        # Find the hlds.exe process
        hlds_hwnd = None

        for proc in psutil.process_iter(['name', 'pid']):
            try:
                if proc.info['name'].lower() == 'hlds.exe':
                    target_pid = proc.info['pid']
                    hwnds = []

                    # Find window handle for this process
                    def callback(hwnd, lparam):
                        if ctypes.windll.user32.IsWindowVisible(hwnd):
                            pid = wintypes.DWORD()
                            ctypes.windll.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                            if pid.value == target_pid:
                                hwnds.append(hwnd)
                        return True

                    EnumWindowsProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
                    ctypes.windll.user32.EnumWindows(EnumWindowsProc(callback), 0)

                    if hwnds:
                        hlds_hwnd = hwnds[0]
                        break
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass

        if not hlds_hwnd:
            print('Could not find hlds.exe console window')
            return False

        # Send the 'say' command to the console
        command = f'say {message}\r\n'
        for char in command:
            ctypes.windll.user32.PostMessageW(hlds_hwnd, 0x0102, ord(char), 0)  # WM_CHAR

        print(f'Console message sent successfully: {message}')
        return True

    except Exception as e:
        print(f'Console message error: {e}')
        return False

def kill_server_process():
    """Kill the hlds.exe process"""
    for proc in psutil.process_iter(['name']):
        try:
            if proc.info['name'].lower() == 'hlds.exe':
                proc.kill()
                print('Killed hlds.exe process')
                return True
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
    print('hlds.exe process not found')
    return False

def verify_directories(source_dir, dest_dir, steam_id_filter=None):
    """Verify that both directories have the same content"""
    try:
        source_files = get_all_files(source_dir)
        dest_files = get_all_files(dest_dir)

        # If filtering by Steam ID, only check those files
        if steam_id_filter:
            source_files = [f for f in source_files if steam_id_filter in os.path.basename(f)]
            dest_files = [f for f in dest_files if steam_id_filter in os.path.basename(f)]

        # Check if both have the same number of files
        if len(source_files) != len(dest_files):
            return {
                'success': False,
                'error': f'File count mismatch (source: {len(source_files)}, dest: {len(dest_files)})'
            }

        # Check if all files exist in both directories
        for file in source_files:
            relative_path = os.path.relpath(file, source_dir)
            dest_file = os.path.join(dest_dir, relative_path)

            if not os.path.exists(dest_file):
                return {
                    'success': False,
                    'error': f'Missing file: {relative_path}'
                }

            # Compare file sizes
            source_size = os.path.getsize(file)
            dest_size = os.path.getsize(dest_file)

            if source_size != dest_size:
                return {
                    'success': False,
                    'error': f'Size mismatch for: {relative_path}'
                }

        return {'success': True}
    except Exception as e:
        return {'success': False, 'error': str(e)}

def get_all_files(directory):
    """Recursively get all files in a directory"""
    files = []
    for root, dirs, filenames in os.walk(directory):
        for filename in filenames:
            files.append(os.path.join(root, filename))
    return files

# Run the bot
bot.run(config['token'])
