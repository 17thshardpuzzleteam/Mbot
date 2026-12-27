# puzzle.py
import asyncio

import discord
from discord import HTTPException
from discord.ext import commands
import gspread
import random
import numpy as np
from datetime import datetime, timedelta
from multiprocessing import Lock

from dotenv import load_dotenv
from matplotlib import pyplot
import io
import math
import time

from utils.db import DBase
from utils.drive import Drive
import os
import asyncio


# A cog for puzzle management
# !nexus
# !create
# !solve
# !update
# !checksetup

# 1) The "hunt" db table must be updated with nexus and folder links (through !login update in cogs/hunt.py)
# 2) Nexus sheet must have correct formatting
#      -columns: Channel ID, Round, Number, Puzzle Name, Answer, Spreadsheet Link, Priority, Notes, Created At, Solved At
#      -first entry under Spreadsheet Link must be url to a puzzle template sheet
# 3) Folder must be shared with google service account
from utils.queued_vc_contact_update import QueuedVCContactUpdate


class HuntCog(commands.Cog):

    def __init__(self, bot):
        load_dotenv()
        self.bot = bot
        self.mark = '✅'
        self.drive = Drive()
        self.vc_delete_queue = []
        # LRU cache for VCs to prevent excessive sheets API reads
        self.contact_cache = []
        self.contact_cache_data = {}
        self.cache_max_size = 50
        self.contact_update_queue = {}
        self.contact_update_thread = None
        self.contact_update_lock = Lock()

    # discord management functions

    def channel_get_by_id(self,ctx,channelid):
        try:
            channel = discord.utils.get(ctx.guild.channels, id=channelid)
            return channel
        except:
            return False

    def check_category_channel_list(self, ctx, name):
        ''' check if channel name already exists in current category '''

        category = ctx.message.channel.category
        channelall = category.text_channels
        names = [item.name for item in channelall]
        if name in names:
            return True
        else:
            return False

    def check_server_category_list(self,ctx,name):
        ''' bool: return [True] if category/round name exists in server '''

        categoryall = ctx.guild.categories
        names = [item.name for item in categoryall]
        if name in names:
            return True
        else:
            return False

    def check_server_channel_list(self,ctx,name):
        ''' bool: return [True] if puzzle name exists in server '''

        channelall = ctx.message.channel.category.text_channels
        names = [item.name for item in channelall]
        if name in names:
            return True
        else:
            return False

    async def channel_create(self, ctx, hunt_info, name, category=None):
        if not category:
            category = ctx.message.channel.category
        text_channel = await category.create_text_channel(name=name)
        await text_channel.move(beginning=True, offset=1)
        voice_channel = await category.create_voice_channel(name=name) if self.is_bighunt(hunt_info) else None
        if voice_channel is not None:
            await voice_channel.move(beginning=True, offset=1)
        return [text_channel, voice_channel]

    async def channel_rename(self,ctx,channel,newname):
        if channel.name.startswith('✅'):
            newname = '✅' + newname
        channel.name = newname
        await channel.edit(name=newname)

    async def channel_delete(self,ctx,channelid):
        channel = ctx.guild.get_channel(int(channelid))
        await channel.delete()

    async def voice_channel_delayed_delete(self, ctx, vc, puzzlename, solve_message):
        # delete the vc after 2 minutes
        await asyncio.sleep(120)
        try:
            await discord.utils.get(ctx.guild.channels, id=vc).delete()
        except AttributeError:
            pass
        for deletion in self.vc_delete_queue:
            if deletion[1] == vc:
                self.vc_delete_queue.remove(deletion)
                break
        await solve_message.edit(content='`{}` marked as solved!'.format(puzzlename))

    async def send_log_message(self, ctx, hunt_info, msg):
        if hunt_info['logfeed'] is None:
            return
        logchannel = discord.utils.get(ctx.guild.channels, id=int(hunt_info['logfeed']))
        # if the log channel doesn't exist, just fail silently
        if logchannel is None:
            return
        await logchannel.send(msg)

    # nexus management functions

    async def get_hunt_db_info(self, ctx):
        try:
            return DBase(ctx).hunt_get_row(ctx.guild.id, ctx.message.channel.category.id)
        except Exception as e:
            await ctx.send(str(e))
            return {}

    def get_round_db_info(self, ctx, round_name=None, round_marker=None):
        if round_name is not None:
            return DBase(ctx).round_get_row(ctx.guild.id, name=round_name)
        elif round_marker is not None:
            return DBase(ctx).round_get_row(ctx.guild.id, marker=round_marker)
        return DBase(ctx).round_get_row(ctx.guild.id, category_id=ctx.message.channel.category.id)

    def get_puzzle_db_info(self, ctx, hunt_category_id, puzzle_name=None):
        if puzzle_name is not None:
            return DBase(ctx).puzzle_get_row(ctx.guild.id, hunt_category_id, name=puzzle_name)
        return DBase(ctx).puzzle_get_row(ctx.guild.id, hunt_category_id, channel_id=ctx.message.channel.id)

    def get_puzzle_db_feeders(self, ctx, hunt_category_id, puzzle_name=None):
        if puzzle_name is not None:
            return DBase(ctx).puzzle_get_feeders(ctx.guild.id, hunt_category_id, name=puzzle_name)
        return DBase(ctx).puzzle_get_feeders(ctx.guild.id, hunt_category_id, channel_id=ctx.message.channel.id)

    def is_bighunt(self, hunt_info):
        return hunt_info['is_bighunt'] or False

    async def get_hunt_role_id(self, ctx, hunt_info):
        return hunt_info['role_id']


    async def check_hunt_role(self, ctx, hunt_info):
        ''' check if user has role for current hunt '''

        # res = list(results)
        # no hunt role set
        try:
            hunt_info['role_id']
        except KeyError:
            return False
        if hunt_info['role_id'] == 'none':
            return True
        else:
            roleid = int(hunt_info['role_id'])
            status = discord.utils.get(ctx.author.roles, id=roleid)
            # role is not correct
            if not status:
                await ctx.send('Missing role for current hunt. ')
                return False
            # role is correct
            else: 
                return True

    def get_round_name_from_marker(self, ctx, marker):
        round_info = DBase(ctx).round_get_row(ctx.guild.id, marker=marker)
        if round_info is not None:
            return round_info['name']
        return 'Unsorted'

    def nexus_get_url(self, hunt_info):
        return hunt_info['nexus']

    def nexus_get_wkbook(self,url):
        nexus_key = max(url.split('/'),key=len)
        gclient = self.drive.gclient()
        wkbook = gclient.open_by_key(nexus_key)
        return wkbook

    def nexus_get_sheet(self,url):
        nexus_key = max(url.split('/'),key=len)
        gclient = self.drive.gclient()
        wkbook = gclient.open_by_key(nexus_key)
        sheet = wkbook.sheet1
        return sheet

    def nexus_sort_columns(self,headings):
        """
        make nexus column order independent
        return a dict of column names with their indicies
        assume all in label_key exists in nexus
        """

        label_key = ['Channel ID','Voice Channel ID','Round','Number','Puzzle Name','Answer','Spreadsheet Link','Priority','Notes','Created At','Solved At']
        lib = {}
        for n in range(0,len(label_key)):
            label = label_key[n]
            index = int(headings.index(label))
            lib[label] = [index]

        return lib

    def nexus_add_puzzle(self, hunt_info, nexussheet, nexus_data, puzzlechannel, voicechannel, puzzlename, puzzlesheeturl, roundmarker, is_meta):
        """ add channel id, puzzle name, link, priority=New """

        # sort headings
        headings = nexus_data[0]
        lib = self.nexus_sort_columns(headings)

        # new row for puzzle
        temp = ['' for item in range(0,len(headings))]
        temp[lib['Channel ID'][0]] = str(puzzlechannel.id)
        if self.is_bighunt(hunt_info):
            temp[lib['Voice Channel ID'][0]] = str(voicechannel.id)
        if is_meta:
            temp[lib['Number'][0]] = 'M'
        temp[lib['Priority'][0]] = 'New'
        temp[lib['Puzzle Name'][0]] = puzzlename
        temp[lib['Spreadsheet Link'][0]] = puzzlesheeturl
        # TODO sync this with database time
        temp[lib['Created At'][0]] = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
        if roundmarker:
            temp[lib['Round'][0]] = roundmarker

        # append row to end of nexus puzzle list
        rownum = len(nexus_data)+1
        table_range = 'A'+str(rownum)+':'+gspread.utils.rowcol_to_a1(rownum,len(headings))
        nexussheet.append_row(temp,table_range=table_range)

    def puzzle_sheet_make(self,nexus_data,puzzlename):
        """ copy template sheet from link in Nexus and return link to new sheet """

        # sort headings
        headings = nexus_data[0]
        lib = self.nexus_sort_columns(headings)
        
        # assume template url is in ROW 2 under Spreadsheet Link
        template_url = nexus_data[1][lib['Spreadsheet Link'][0]]
        template_key = max(template_url.split('/'),key=len)

        # make copy of template sheet
        gclient = self.drive.gclient()
        newsheet = gclient.copy(template_key,title=puzzlename, copy_permissions=False)
        newsheet_url = "https://docs.google.com/spreadsheets/d/%s" % newsheet.id
        return newsheet_url

    def make_hunt_nexus(self, hunt_name, hunt_folder):
        hunt_folder_id = max(hunt_folder.split('/'), key=len)
        hunt_folder_id = hunt_folder_id.split('?')[0]
        nexus_id = os.getenv('BASE_NEXUS_ID') if os.getenv('BASE_NEXUS_ID') is not None else '1JssBgYG4w5YXVn9MFLlv4vvzT8UiGnj5h35YdvPyTus'
        template_id = os.getenv('BASE_TEMPLATE_ID') if os.getenv('BASE_TEMPLATE_ID') is not None else '1n8zCDjLHC8p1R2Jw_c3TDaNOpip52fZhVtNqA1hU9bg'
        nexus = self.drive.gclient().copy(nexus_id, title='#NEXUS ' + hunt_name, folder_id=hunt_folder_id, copy_permissions=False)
        template = self.drive.gclient().copy(template_id, title='#TEMPLATE ' + hunt_name, folder_id=hunt_folder_id, copy_permissions=False)
        nexus.get_worksheet(0).update('G2', 'https://docs.google.com/spreadsheets/d/%s' % template.id)
        return 'https://docs.google.com/spreadsheets/d/%s' % nexus.id

    def cache_vc_for_contact(self, voice_channel_id, puzzle_url):
        if voice_channel_id in self.contact_cache:
            # set this vc to most recently accessed
            self.contact_cache.remove(voice_channel_id)
            self.contact_cache.append(voice_channel_id)
        else:
            if len(self.contact_cache) >= self.cache_max_size:
                least_recent_channel_id = self.contact_cache.pop(0)
                self.contact_cache_data.pop(least_recent_channel_id)
            self.contact_cache.append(voice_channel_id)
            self.contact_cache_data[voice_channel_id] = puzzle_url

    async def update_vc_contacts_wrapper(self):
        try:
            await self.update_vc_contacts()
        except Exception as e:
            # can't do much aside from reset and try again
            print(e)
            self.contact_update_thread = None

    async def update_vc_contacts(self):
        # adds all users after 1 minute
        await asyncio.sleep(5)

        with self.contact_update_lock:
            for channel_id in self.contact_update_queue.keys():
                sheet_url = None
                if channel_id in self.contact_cache:
                    sheet_url = self.contact_cache_data[channel_id]
                    if sheet_url is None:
                        continue
                else:
                    channel = self.contact_update_queue[channel_id].get_channel()
                    try:
                        hunt_info = DBase(None).hunt_get_row(channel.guild.id, channel.category.id)
                    except Exception as e:
                        self.cache_vc_for_contact(channel.id, None)
                        continue
                    nexus_url = self.nexus_get_url(hunt_info)
                    if not nexus_url:
                        self.cache_vc_for_contact(channel.id, None)
                        continue
                    nexus_sheet = self.nexus_get_sheet(nexus_url)
                    data_all = nexus_sheet.get_all_values()
                    headings = data_all[0]
                    lib = self.nexus_sort_columns(headings)

                    data_id = [item[lib['Voice Channel ID'][0]] for item in data_all]
                    try:
                        row_select = data_id.index(str(channel.id)) + 1
                    except ValueError:
                        self.cache_vc_for_contact(channel.id, None)
                        continue
                    col_select = lib['Spreadsheet Link'][0]
                    sheet_url = data_all[row_select - 1][col_select]
                    self.cache_vc_for_contact(channel.id, sheet_url)

                try:
                    contact_sheet = self.drive.gclient().open_by_url(sheet_url).worksheet('Contact')
                except gspread.WorksheetNotFound:
                    continue

                contact_data = contact_sheet.get_all_values()
                users = [item[1] for item in contact_data]

                additions = self.contact_update_queue[channel_id].get_to_add()
                additions_made = []
                sheet_additions = []
                for i in range(0, len(additions)):
                    try:
                        users.index(additions[i])
                    except ValueError:
                        try:
                            additions_made.index(additions[i])
                        except ValueError:
                            additions_made.append(additions[i])
                            sheet_additions.append([additions[i]])
                start_row = len(contact_data) + 1
                end_row = start_row + len(sheet_additions) - 1
                contact_sheet.update('B' + str(start_row) + ':B' + str(end_row), sheet_additions)

            self.contact_update_queue = {}
            self.contact_update_thread = None
        return

    async def watch_db(self, ctx):
        while True:
            hunt_info = await self.get_hunt_db_info(ctx)
            updated_puzzles = DBase(ctx).puzzles_get_updated(ctx.guild.id, hunt_info['category_id'])
            for puzzle in updated_puzzles:
                # if the puzzle doesn't exist, create it
                if puzzle['channel_id'] < 0:
                    await self.create_puzzle(ctx, query=puzzle['name'] + ' -round=' + puzzle['marker'], hunt_info=hunt_info, db_id=puzzle['id'])
                # if the puzzle should be solve, make it so
                if puzzle['answer'] is not None and not ctx.guild.get_channel(puzzle['channel_id']).name.startswith(self.mark):
                    await self.solve_puzzle(ctx, query=puzzle['answer'], db_channel=puzzle['channel_id'])
            # regardless of what we've done, mark all of the updates as resolved
            DBase(ctx).puzzles_resolve_updated(list(map(lambda p: str(p['id']), updated_puzzles)))

            await asyncio.sleep(5)

    # events #

    @commands.Cog.listener()
    async def on_voice_state_update(self, member, before, after):
        if after.channel is None:
            return

        with self.contact_update_lock:
            try:
                update = self.contact_update_queue[after.channel.id]
                update.add_another(member.mention)
            except KeyError:
                update = QueuedVCContactUpdate(after.channel, member.mention)
                self.contact_update_queue[after.channel.id] = update
            if self.contact_update_thread is None:
                self.contact_update_thread = asyncio.create_task(self.update_vc_contacts_wrapper())

    # begin bot commands #

    @commands.command()
    async def help(self,ctx,*,query=None):
        try:
            hunt_info = DBase(ctx).hunt_get_row(ctx.guild.id, ctx.message.channel.category.id)
            is_bighunt = self.is_bighunt(hunt_info)
        except Exception as e:
            is_bighunt = True
        if not is_bighunt:
            embed = discord.Embed(
                title='Commands',
                colour=discord.Colour.dark_grey(),
                description='Generally you only need the basic functions. Typing a command will usually give more details for it. '
            )
            embed.add_field(name=' Basic Functions',value=
                '`!login`\n'\
                '`!nexus [-unsolved]`\n'\
                '`!create Puzzle Name`\n'\
                '`!contact [add|list]`\n'\
                '`!solve ANSWER`\n',inline=False)
            embed.add_field(name='Other Functions',value=
                '`!multicreate [Puzzle Names (split by line)]`\n'\
                '`!note [backsolve]`\n'\
                '`!update [-name=New Puzzle Name]`\n'\
                '`!undosolve`\n'\
                '`!graph [fill]`\n'\
                'Admin: `!login update`, `!checksetup`, `!bighunt`, `!stat`, `!rmc check`, `!arc`',inline=False)
            embed.add_field(name='Tools',value=
                '`!n`: Nutrimatic; `!cc`: Caesar; `!vig`: Vigenere; `!alpha`: A1Z26; `!atbash`: atbash; `!atom`: Elements\n'\
                '`!tag topic`: Cheatsheets and links (topic=braille,morse,etc)',inline=False)
            embed.add_field(name='Fun',value='`!sz`, `!flip`, `!dice [N S]`, `engage`, talk to M-Bot :)',inline=False)
            embed.set_footer(text='https://github.com/Moonrise55/Mbot')
            await ctx.send(embed=embed)
        else: 
            embed = discord.Embed(
                title='Commands',
                colour=discord.Colour.dark_grey(),
                description='All our solving data is summarized in a google sheet called `#Nexus`. Do **not** edit it directly. '\
                'Generally you only need the basic functions. Typing a command will usually give more details for it, but ask if you are uncertain about anything :) '
            )
            embed.add_field(name=' Basic Functions',value=
                '`!login` to show our team info and drive links\n'\
                '`!nexus` to show all puzzles list\n'\
                '`!createround Round Name -marker=:emoji:` to setup category for a new round\n'\
                '`!create Puzzle Name` to setup channel/sheet for a new puzzle (use in the general channel for the correct round!)\n'\
                '`!contact [add|list]` to add yourself as a contact for a puzzle or view all puzzle contacts\n'\
                '`!solve ANSWER` to mark a puzzle as solved\n',inline=False)
            embed.add_field(name='Other Functions',value=
                '`!nexus -unsolved` to show only unsolved puzzles \n'\
                '`!nexus -round=Round Name` to show puzzles from only one round\n'\
                '`!listrounds` (`!rounds`) to show all hunt rounds \n'\
                '`!multicreate [Puzzle Names (split by line)]`\n'\
                '`!note backsolve` to leave short solving notes about the puzzle\n'\
                '`!update [-name=Name]` to update a field in Nexus\n'\
                '`!undosolve` in case you marked the wrong puzzle solved\n'\
                '`!graph [fill]` to generate a progress graph\n'\
                'Admin: `!login update`, `!checksetup`, `!bighunt`, `!stat`',inline=False)
            embed.add_field(name='Tools',value=
                '`!n`: Nutrimatic; `!cc`: Caesar; `!vig`: Vigenere; `!alpha`: A1Z26; `!atbash`: atbash; `!atom`: Elements\n'\
                '`!tag topic`: Cheatsheets and links (topic=braille,morse,etc)',inline=False)
            embed.add_field(name='Fun',value='`!iihy`, `!sz`, `!flip`, `!dice [N S]`, `engage`, talk to M-Bot :)',inline=False)
            embed.set_footer(text='https://github.com/Moonrise55/Mbot')
            await ctx.send(embed=embed)

    @commands.command()
    @commands.guild_only()
    async def nexus(self,ctx,*,query=None):
        """ 
        display list of puzzles and solutions
        can flag by round or unsolved 
        """

        hunt_info = await self.get_hunt_db_info(ctx)

        async def send_nexus(nexus):
            try:
                await ctx.send(embed=nexus)
            except HTTPException:
                new_embed = discord.Embed(
                    title='Shardboard Link' if self.is_bighunt(hunt_info) else 'Nexus Link',
                    colour=discord.Colour(0xfffff0),
                    url=os.getenv('SHARDBOARD_URL') if self.is_bighunt(hunt_info) else nexus_url
                )
                new_embed.add_field(name="Note",
                                    value="Puzzle list exceeds the Discord character limit. Try using `-unsolved` or `-round=[round]` instead.")
                await ctx.send(embed=new_embed)

        # fetch nexus data and sort headings
        nexus_url = self.nexus_get_url(hunt_info)
        if not nexus_url:
            return
        nexus_wkbook = self.nexus_get_wkbook(nexus_url)
        nexus_sheet = nexus_wkbook.get_worksheet(0)
        data_all = nexus_sheet.get_all_values()
        headings = data_all[0]
        lib = self.nexus_sort_columns(headings)

        # want: puzzle channel mention (linked), answer, round
        data_channel = [item[lib['Channel ID'][0]] for item in data_all[2:]]
        data_round = ['Unsorted' if item[lib['Round'][0]] == '' else item[lib['Round'][0]] for item in data_all[2:]]
        data_round_name = ['Unsorted' if item[lib['Round'][0]] == '' else item[lib['Round'][0]] if not self.is_bighunt(hunt_info)
            else self.get_round_name_from_marker(ctx, item[lib['Round'][0]]) for item in data_all[2:]]
        data_number = ['-' if item[lib['Number'][0]] == '' else item[lib['Number'][0]] for item in data_all[2:]]
        data_answer = ['-' if item[lib['Answer'][0]] == '' else item[lib['Answer'][0]] for item in data_all[2:]]

        data_name = []
        for j, item in enumerate(data_channel):
            if item == '':
                data_name.append('-')
            else:
                try:
                    channel = discord.utils.get(ctx.guild.channels, id=int(item))
                    data_name.append(channel.mention)
                except:
                    nameidx = lib['Puzzle Name'][0]
                    datatemp = data_all[2:][j]
                    data_name.append(datatemp[int(nameidx)])

        # remove empty rows
        while '' in data_channel:
            for n in range(0, len(data_channel)):
                if not data_channel[n]:
                    del data_channel[n]
                    del data_round[n]
                    del data_number[n]
                    del data_name[n]
                    del data_answer[n]
                    break

        embed = discord.Embed(
            title='Shardboard Link' if self.is_bighunt(hunt_info) else 'Nexus Link',
            colour=discord.Colour(0xfffff0),
            url=os.getenv('SHARDBOARD_URL') if self.is_bighunt(hunt_info) else nexus_url
        )

        current_round_token = ''
        if self.is_bighunt(hunt_info):
            # check if current category is a round in the nexus
            current_round_id = ctx.channel.category.id
            round_info = self.get_round_db_info(ctx)
            if round_info is not None:
                current_round_token = round_info['marker']
            # if not in a category and no flags specified, go for "all"
            elif not query:
                query = "-all"
        # if hunt is not a bighunt and no flags specified, also go for "all"
        elif not query:
            query = "-all"

        if query:
            if query == '-unsolved':
                names = ''
                for n in range(0, len(data_name)):
                    if data_answer[n] == '-':
                        names += data_round[n] + '-' + data_number[n] + ': ' + data_name[n] + '\n'
                embed.add_field(name='Unsolved', value=names, inline=True)
                await send_nexus(nexus=embed)
                return
            elif query == '-all':
                rounds = np.unique(data_round)
                for level in rounds:
                    names = ''
                    for n in range(0, len(data_name)):
                        if data_round[n] == level:
                            names += data_number[n] + ': ' + data_name[n] + ' (' + data_answer[n] + ')' + '\n'
                    embed.add_field(name='Round: ' + str(level), value=names, inline=False)
                await send_nexus(nexus=embed)
                return
            elif '-round=' in query:
                round_token = query.split('=')[1]
                if round_token in data_round or round_token in data_round_name:
                    current_round_token = round_token
                else:
                    await ctx.send('No such round found.')
            else:
                await ctx.send('Accepted flags: `-round=`, `-all`, or `-unsolved`')
                return

        # this block will be reached if -round is in the query OR if no flags are used in a bighunt category
        names = ''
        for n in range(0, len(data_name)):
            if data_round[n] == current_round_token or data_round_name[n] == current_round_token:
                names += data_number[n] + ': ' + data_name[n] + ' (' + data_answer[n] + ')' + '\n'
        embed.add_field(name='Round: ' + current_round_token, value=names, inline=False)
        await send_nexus(nexus=embed)

    @commands.command(aliases=['rounds','listround','listrounds'])
    @commands.guild_only()
    async def list_rounds(self,ctx,*,query=None):
        ''' list all rounds in nexus'''

        hunt_info = await self.get_hunt_db_info(ctx)

        if not self.is_bighunt(hunt_info):
            await ctx.send("This command is only available in bighunt mode.")

        nexus_url = self.nexus_get_url(hunt_info)
        if not nexus_url:
            return
        data_all = self.nexus_get_wkbook(nexus_url).get_worksheet(2).get_all_values()

        embed = discord.Embed(
            title='Shardboard Link' if self.is_bighunt(hunt_info) else 'Nexus Link',
            colour=discord.Colour(0xfffff0),
            url=os.getenv('SHARDBOARD_URL') if self.is_bighunt(hunt_info) else nexus_url
        )

        roundnames = [item[0] for item in data_all[3:]]
        generalids = [item[2] for item in data_all[3:]]

        names = ''
        for idx,name in enumerate(roundnames):
            channel = discord.utils.get(ctx.guild.channels, id=int(generalids[idx]))
            names += name+': '+channel.mention+'\n'

        embed.add_field(name='All Rounds',value=names,inline=False)
        await ctx.send(embed=embed)

    @commands.command(aliases=['createround', 'round'])
    @commands.guild_only()
    async def create_round(self, ctx, *, query=None):
        """ round creation script to
        1) make category named by round
        2) make a general text channel
        3) make a voice channel
        4) add category id... somewhere in nexus?
        """

        hunt_info = await self.get_hunt_db_info(ctx)

        if not self.is_bighunt(hunt_info):
            await ctx.send("This command is only available in bighunt mode.")
            return

        if not query:
            await ctx.send('`!round Some Round Name Here -marker=marker`')
            return

        if '-marker=' in query:
            name, marker = query.split(' -marker=')
        else:
            await ctx.send('`!round Some Round Name Here -marker=marker`')
            return

        # fetch nexus data
        nexus_url = self.nexus_get_url(hunt_info)
        if not nexus_url:
            return
        nexuswkbook = self.nexus_get_wkbook(nexus_url)
        nexussheet = nexuswkbook.sheet1
        nexus_data = nexussheet.get_all_values()

        hunt_info = await self.get_hunt_db_info(ctx)
        # do the round creation things
        role_id = await self.get_hunt_role_id(ctx, hunt_info)
        if hunt_info['logfeed'] is not None:
            position = discord.utils.get(ctx.guild.channels, id=int(hunt_info['logfeed'])).category.position
        else:
            position = ctx.message.channel.category.position
        if role_id is not None:
            rolehunt = discord.utils.get(ctx.guild.roles, id=role_id)
            botmember = self.bot.user
            overwrites = {
                    ctx.guild.default_role: discord.PermissionOverwrite(read_messages=False, connect=False),
                    rolehunt: discord.PermissionOverwrite(read_messages=True, send_messages=True, connect=True, speak=True),
                    botmember: discord.PermissionOverwrite(read_messages=True, send_messages=True, manage_channels=True,connect=True,manage_messages=True)
                    }
            newcategory = await ctx.guild.create_category(name,overwrites=overwrites,position=position)
        else:
            newcategory = await ctx.guild.create_category(name,position=position)
        newchannel = await newcategory.create_text_channel(name=marker + '-' + name + '-general', position=0)
        newvoicechannel = await newcategory.create_voice_channel(name='ROUND: ' + name, position=0)
        newsheet_url = self.puzzle_sheet_make(nexus_data, "ROUND: " + name + " " + marker)
        msg = await newchannel.send(newsheet_url)
        await msg.pin()

        DBase(ctx).round_insert_row(ctx.guild.id, newcategory.id, hunt_info['category_id'], name, marker)

        # send feedback on round creation
        now = datetime.utcnow() - timedelta(hours=5)
        dt_string = now.strftime("%Y/%m/%d %H:%M:%S")
        await ctx.send(':orange_circle: Round created: `{}` ~~~ Create new puzzles in this round from {}'.format(newcategory, newchannel.mention))
        await self.send_log_message(ctx, hunt_info, '[' + dt_string + ' EST] :orange_circle: Round created: `{}` ~~~ Create new puzzles in this round from {}'.format(newcategory, newchannel.mention))

    @commands.command(aliases=['create','createpuzzle', 'puzzle'])
    @commands.guild_only()
    async def create_puzzle(self, ctx, *, query=None, is_multi=False, hunt_info=None, db_id=None):
        """ puzzle creation script to
        1) make channel
        2) copy template sheet
        3) add nexus entry
        """

        if not query:
            await ctx.send('`!create Some Puzzle Name Here -round=1`')
            return False

        if hunt_info is None:
            hunt_info = await self.get_hunt_db_info(ctx)

        nexus_url = self.nexus_get_url(hunt_info)
        if not nexus_url:
            return
        nexuswkbook = self.nexus_get_wkbook(nexus_url)
        roundcategory = None
        roundmarker = None

        query_parts = query.split(' -')
        puzzlename = query_parts[0]
        roundname = None
        is_meta = False
        for part in query_parts[1:]:
            if part.startswith('round'):
                roundname = part.split('=')[1]
            elif part.startswith('meta'):
                is_meta = True

        if roundname is not None:
            if self.is_bighunt(hunt_info):
                # check if requested round exists in nexus, if it does assume the category exists
                round_info = self.get_round_db_info(ctx, round_name=roundname)
                if round_info is not None:
                    roundcategory = discord.utils.get(ctx.guild.channels, id=round_info['category_id'])
                    roundmarker = round_info['marker']
                else:
                    round_info = self.get_round_db_info(ctx, round_marker=roundname)
                    if round_info is not None:
                        roundcategory = discord.utils.get(ctx.guild.channels, id=round_info['category_id'])
                        roundname = round_info['name']
                        roundmarker = round_info['marker']
                    else:
                        await ctx.send('Round name `{}` does not exist for this hunt. Please create it first using `!createround`'.format(roundname))
                        return False
        elif self.is_bighunt(hunt_info):
            roundname = ctx.channel.category.name
            roundid = ctx.channel.category.id
            # check if current category is a round in the nexus
            round_info = self.get_round_db_info(ctx)
            if round_info is not None:
                roundcategory = discord.utils.get(ctx.guild.channels, id=round_info['category_id'])
                roundmarker = round_info['marker']
                pass
            else:
                await ctx.send(
                    'Cannot create a puzzle in this category. Current category `{}` is not a round. '.format(roundname))
                return False

        nexus_sheet = nexuswkbook.sheet1
        nexus_data = nexus_sheet.get_all_values()

        # check existence of puzzle in channels and database
        if not self.is_bighunt(hunt_info) and self.check_category_channel_list(ctx, puzzlename):
            await ctx.send('Channel named `{}` already exists in current category.'.format(puzzlename))
            return False
        elif self.is_bighunt(hunt_info) and self.check_server_channel_list(ctx, puzzlename):
            await ctx.send('Channel named `{}` already exists in current server.'.format(puzzlename))
            return False
        if not db_id is not None:
            puzzle = self.get_puzzle_db_info(ctx, hunt_info['category_id'], puzzle_name=puzzlename)
            if puzzle is not None:
                await ctx.send('Puzzle named `{}` already exists in Nexus.'.format(puzzlename))
                return False

        if not is_multi:
            infomsg = await ctx.send(':yellow_circle: Creating puzzle `{}`'.format(puzzlename))

        # puzzle creation sequence
        newchannels = await self.channel_create(ctx, hunt_info, name=puzzlename, category=roundcategory)
        newsheet_url = self.puzzle_sheet_make(nexus_data, puzzlename)
        msg = await newchannels[0].send(newsheet_url)
        await msg.pin()
        self.nexus_add_puzzle(nexussheet=nexus_sheet, hunt_info=hunt_info, nexus_data=nexus_data, puzzlechannel=newchannels[0], voicechannel=newchannels[1], puzzlename=puzzlename, puzzlesheeturl=newsheet_url, roundmarker=roundmarker, is_meta=is_meta)
        if db_id is not None:
            update_info = [
                ('channel_id', newchannels[0].id),
                ('voice_channel_id', newchannels[1].id if newchannels[1] is not None else None),
                ('spreadsheet_link', newsheet_url)
            ]
            DBase(ctx).puzzle_update_row(update_info, ctx.guild.id, hunt_info['category_id'], puzzle_id=db_id)
        else:
            DBase(ctx).puzzle_insert_row(ctx.guild.id, hunt_info['category_id'], newchannels[0].id, newchannels[1].id if newchannels[1] is not None else None, puzzlename, newsheet_url, is_meta, roundname)
        if self.is_bighunt(hunt_info):
            self.cache_vc_for_contact(newchannels[1].id, newsheet_url)

        # send final feedback
        if not is_multi:
            if self.is_bighunt(hunt_info):
                await infomsg.edit(content=':yellow_circle: Puzzle created: {} (Round: `{}`)'.format(newchannels[0].mention, roundname))
                now = datetime.utcnow() - timedelta(hours=5)
                dt_string = now.strftime("%Y/%m/%d %H:%M:%S")
                await self.send_log_message(ctx, hunt_info, '[' + dt_string + ' EST] :yellow_circle: Puzzle created: {} (Round: `{}`)'.format(newchannels[0].mention, roundname))
            else:
                await infomsg.edit(content=':yellow_circle: Puzzle created: {}'.format(newchannels[0].mention))

        return [newchannels[0].mention, roundname]

    @commands.command(aliases=['multicreate'])
    @commands.guild_only()
    async def multicreate_puzzles(self, ctx, *, query=None):
        """ create multiple puzzles with one command """
        hunt_info = await self.get_hunt_db_info(ctx)
        lines = query.splitlines()
        info_content = [':yellow_circle: Creating puzzle `{}`'.format(line.split('-round=')[0]) for line in lines]
        infomsg = await ctx.send('\n'.join(info_content))
        rets = [await self.create_puzzle(ctx, query=line, is_multi=True, hunt_info=hunt_info) for line in lines]
        msg_edit = []
        log_message = []
        now = datetime.utcnow() - timedelta(hours=5)
        dt_string = now.strftime("%Y/%m/%d %H:%M:%S")
        for i in range(len(info_content)):
            if self.is_bighunt(hunt_info):
                msg_edit.append(':yellow_circle: Puzzle created: {} (Round: `{}`)'.format(rets[i][0], rets[i][1]) if rets[i] else info_content[i])
                # no original status in log channel -- just ignore if failed
                if rets[i]:
                    log_message.append('[' + dt_string + ' EST] :yellow_circle: Puzzle created: {} (Round: `{}`)'.format(rets[i][0], rets[i][1]))
            else:
                msg_edit.append(':yellow_circle: Puzzle created: {}'.format(rets[i][0]) if rets[i] else info_content[i])
        await infomsg.edit(content='\n'.join(msg_edit))
        if self.is_bighunt(hunt_info):
            await self.send_log_message(ctx, hunt_info, '\n'.join(log_message))

    @commands.command(aliases=['solve'])
    @commands.guild_only()
    async def solve_puzzle(self, ctx, *, query=None, db_channel=None):
        """ update puzzle in nexus with answer and solved priority """

        hunt_info = await self.get_hunt_db_info(ctx)

        if not query:
            await ctx.send('`!solve Red Herring` in appropriate channel')
            return

        # fetch nexus data and sort headings
        nexus_url = self.nexus_get_url(hunt_info)
        if not nexus_url:
            return
        nexus_sheet = self.nexus_get_sheet(nexus_url)
        data_all = nexus_sheet.get_all_values()
        headings = data_all[0]
        lib = self.nexus_sort_columns(headings)

        # update column of choice (row_select) in correct row
        # 1) assume command was run in correct channel unless we have a database channel id
        # 2) assume channel ID exists in nexus 
        data_id = [item[lib['Channel ID'][0]] for item in data_all]
        if db_channel is not None:
            row_select = data_id.index(str(db_channel))+1
        else:
            row_select = data_id.index(str(ctx.channel.id))+1
        edit_row = "A" + str(row_select) + ":" + gspread.utils.rowcol_to_a1(row_select, len(headings))
        row_data = nexus_sheet.get(edit_row)
        col_select = lib['Answer'][0]
        row_data[0][col_select] = query.upper()
        col_select = lib['Priority'][0]
        row_data[0][col_select] = 'Solved'
        col_select = lib['Solved At'][0]
        time = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
        try:
            row_data[0][col_select] = time
        except IndexError:
            row_data[0].append(time)
        nexus_sheet.update(edit_row, row_data)
        if db_channel is not None:
            await ctx.guild.get_channel(db_channel).send('Puzzled solved with answer: ' + query.upper())
        else:
            DBase(ctx).puzzle_update_row([('answer', query.upper()), ('priority', 'Solved'), ('solve_time', datetime.now())], ctx.guild.id, hunt_info['category_id'], channel_id=ctx.message.channel.id)

        # update sheet to indicate solve
        col_select = lib['Puzzle Name'][0]
        puzzle_name = data_all[row_select - 1][col_select]
        col_select = lib['Spreadsheet Link'][0]
        puzzle_sheet = self.drive.gclient().open_by_url(data_all[row_select - 1][col_select])
        tabs = puzzle_sheet.worksheets()
        requests = [{
            "updateSheetProperties": {
                "properties": {
                    "sheetId": tab.id,
                    "tabColor": {
                        "red": 0.0,
                        "green": 1.0,
                        "blue": 0.0
                    }
                },
                "fields": "tabColor"
            }
        } for tab in tabs]
        requests.append({
            "updateSpreadsheetProperties": {
                "properties": {
                    "title": "SOLVED: " + puzzle_name
                },
                "fields": "title"
            }
        })
        for tab in tabs:
            if tab.title.upper() == "MAIN":
                requests.append({
                    "repeatCell": {
                        "range": {
                            "sheetId": tab.id,
                            "startRowIndex": 0,
                            "endRowIndex": 4,
                            "startColumnIndex": 0
                        },
                        "cell": {
                            "userEnteredFormat": {
                                "backgroundColor": {
                                    "red": 0.0,
                                    "green": 1.0,
                                    "blue": 0.0
                                }
                            }
                        },
                        "fields": "userEnteredFormat.backgroundColor"
                    }
                })
        puzzle_sheet.batch_update({"requests": requests})

        actual_channel = ctx.guild.get_channel(db_channel) if db_channel is not None else ctx.message.channel
        # prepare to move channel down
        channels = actual_channel.category.text_channels
        offset = -1
        for c in channels:
            if self.mark in c.name:
                break
            offset += 1

        # update user of solve
        puzzlename = data_all[row_select - 1][lib['Puzzle Name'][0]]
        if self.mark not in actual_channel.name:
            emote = random.choice(
                ['gemheart', 'bang', 'face_explode', 'face_hearts', 'face_openmouth', 'face_party', 'face_stars',
                 'party', 'rocket', 'star', 'mbot', 'slug'])
            filepath = './misc/emotes/' + emote + '.png'
            solve_message = await actual_channel.send(content=('`{}` marked as solved!' + (' Voice chat will be deleted in **2 minutes**.' if self.is_bighunt(hunt_info) else '')).format(puzzlename), file=discord.File(filepath))
            await actual_channel.move(beginning=True, offset=offset)
            await actual_channel.edit(name=self.mark + actual_channel.name)

            if self.is_bighunt(hunt_info):
                now = datetime.utcnow() - timedelta(hours=5)
                dt_string = now.strftime("%Y/%m/%d %H:%M:%S")
                await self.send_log_message(ctx, hunt_info, '[' + dt_string + ' EST] :green_circle: Puzzle solved: {} (Round: `{}` ~ Answer: `{}`)'.format(actual_channel.mention, actual_channel.category, query.upper()))
                vc_id = int(data_all[row_select - 1][lib['Voice Channel ID'][0]])
                deletion = (actual_channel.id, vc_id,
                            asyncio.create_task(self.voice_channel_delayed_delete(ctx, vc_id, puzzlename, solve_message)))
                self.vc_delete_queue.append(deletion)
        else:
            await actual_channel.send('Updated solution (again): {}'.format(puzzlename))

    @commands.command(aliases=['undosolve','imessedup','unsolve'])
    @commands.guild_only()
    async def undo_solve_puzzle(self, ctx):
        """ remove solved puzzle changes in nexus (in case !solve is run in the wrong channel) """

        hunt_info = await self.get_hunt_db_info(ctx)

        # cancel VC deletion if necessary
        if self.is_bighunt(hunt_info):
            for vc in self.vc_delete_queue:
                if vc[0] == ctx.channel.id:
                    vc[2].cancel()
                    self.vc_delete_queue.remove(vc)
                    break

        # fetch nexus data and sort headings
        nexus_url = self.nexus_get_url(hunt_info)
        if not nexus_url:
            return
        nexus_sheet = self.nexus_get_sheet(nexus_url)
        data_all = nexus_sheet.get_all_values()
        headings = data_all[0]
        lib = self.nexus_sort_columns(headings)

        # update column of choice (row_select) in correct row
        # assume channel ID exists in nexus 
        data_id = [item[lib['Channel ID'][0]] for item in data_all]
        row_select = data_id.index(str(ctx.channel.id))+1
        edit_row = "A" + str(row_select) + ":" + gspread.utils.rowcol_to_a1(row_select, len(headings))
        row_data = nexus_sheet.get(edit_row)
        col_select = lib['Answer'][0]
        row_data[0][col_select] = ''
        col_select = lib['Priority'][0]
        row_data[0][col_select] = 'New'
        col_select = lib['Solved At'][0]
        row_data[0][col_select] = ''
        nexus_sheet.update(edit_row, row_data)
        DBase(ctx).puzzle_update_row([('answer', None), ('priority', 'New'), ('solve_time', None)], ctx.guild.id, hunt_info['category_id'], channel_id=ctx.message.channel.id)


        # undo the coloring stuff
        col_select = lib['Puzzle Name'][0]
        puzzle_name = data_all[row_select - 1][col_select]
        col_select = lib['Spreadsheet Link'][0]
        puzzle_sheet = self.drive.gclient().open_by_url(data_all[row_select - 1][col_select])
        tabs = puzzle_sheet.worksheets()
        requests = [{
            "updateSheetProperties": {
                "properties": {
                    "sheetId": tab.id
                },
                "fields": "tabColor"
            }
        } for tab in tabs]
        requests.append({
            "updateSpreadsheetProperties": {
                "properties": {
                    "title": puzzle_name
                },
                "fields": "title"
            }
        })
        for tab in tabs:
            if tab.title.upper() == "MAIN":
                requests.append({
                    "repeatCell": {
                        "range": {
                            "sheetId": tab.id,
                            "startRowIndex": 0,
                            "endRowIndex": 4,
                            "startColumnIndex": 0
                        },
                        "cell": {
                            "userEnteredFormat": {}
                        },
                        "fields": "userEnteredFormat.backgroundColor"
                    }
                })
        puzzle_sheet.batch_update({"requests": requests})

        # remake vc if necessary
        if self.is_bighunt(hunt_info) and discord.utils.get(ctx.guild.channels, id=int(data_all[row_select - 1][lib['Voice Channel ID'][0]])) is None:
            vc = await ctx.channel.category.create_voice_channel(name=puzzle_name)
            # this is a separate api edit request, but it should be infrequent enough not to matter
            nexus_sheet.update_cell(row_select, lib['Voice Channel ID'][0]+1, str(vc.id))

        # inform user of undosolve
        await ctx.channel.edit(name=ctx.channel.name.replace(self.mark,''))
        filepath = './misc/emotes/szeth.png'
        await ctx.send(content='Fixed.',file=discord.File(filepath))

        if self.is_bighunt(hunt_info):
            now = datetime.utcnow() - timedelta(hours=5)
            dt_string = now.strftime("%Y/%m/%d %H:%M:%S")
            await self.send_log_message(ctx, hunt_info, '[' + dt_string + ' EST] Puzzle Unsolved: {} (Round: `{}`)'.format(ctx.message.channel.mention, ctx.message.channel.category))

    @commands.command(aliases=['note'])
    @commands.guild_only()
    async def update_nexus_note(self,ctx,*,query=None):
        """ update nexus row by flag of column name """

        hunt_info = await self.get_hunt_db_info(ctx)

        if not query:
            await ctx.send('`!note backsolve` in appropriate channel')
            return

        # fetch nexus data and sort headings
        nexus_url = self.nexus_get_url(hunt_info)
        if not nexus_url:
            return
        nexussheet = self.nexus_get_sheet(nexus_url)
        data_all = nexussheet.get_all_values()
        headings = data_all[0]
        lib = self.nexus_sort_columns(headings)

        # select row of current channel
        # 1) assume command was run in correct channel
        # 2) assume channel ID exists in nexus 
        data_id = [item[lib['Channel ID'][0]] for item in data_all]
        row_select = data_id.index(str(ctx.channel.id))+1

        # update requested columns/fields
        puzzlename = data_all[row_select-1][lib['Puzzle Name'][0]]

        col_select = lib['Notes'][0]+1
        sheet_notes = data_all[row_select - 1][col_select - 1]
        puzzle = self.get_puzzle_db_info(ctx, hunt_info['category_id'])
        db_notes = puzzle['notes'] if puzzle else None

        # Older !note calls stored only the last note in the database.
        if not db_notes or sheet_notes.endswith('; ' + db_notes):
            db_notes = sheet_notes
        if not sheet_notes or db_notes.startswith(sheet_notes + '; '):
            sheet_notes = db_notes

        # Preserve each history if the two have diverged independently.
        def append_note(notes):
            return notes + '; ' + query if notes else query

        nexussheet.update_cell(row_select, col_select, append_note(sheet_notes))
        DBase(ctx).puzzle_update_row([('notes', append_note(db_notes))], ctx.guild.id,
                                     hunt_info['category_id'], channel_id=ctx.message.channel.id)

        await ctx.send('Updated column Notes for puzzle: {}'.format(puzzlename))

    @commands.command(aliases=['unnote', 'undonote', 'removenote'])
    @commands.guild_only()
    async def remove_nexus_note(self,ctx,*,query=None):
        """ update nexus row by flag of column name """

        hunt_info = await self.get_hunt_db_info(ctx)

        # fetch nexus data and sort headings
        nexus_url = self.nexus_get_url(hunt_info)
        if not nexus_url:
            return
        nexussheet = self.nexus_get_sheet(nexus_url)
        data_all = nexussheet.get_all_values()
        headings = data_all[0]
        lib = self.nexus_sort_columns(headings)

        # select row of current channel
        # 1) assume command was run in correct channel
        # 2) assume channel ID exists in nexus
        data_id = [item[lib['Channel ID'][0]] for item in data_all]
        row_select = data_id.index(str(ctx.channel.id))+1

        # update requested columns/fields
        puzzlename = data_all[row_select-1][lib['Puzzle Name'][0]]

        col_select = lib['Notes'][0]+1
        data_notes = [item[lib['Notes'][0]] for item in data_all[2:]]
        if data_notes[row_select-3]:
            notes = data_notes[row_select-3].split(';')
            notes.pop()
            nexussheet.update_cell(row_select, col_select, '; '.join(notes))
            DBase(ctx).puzzle_update_row([('notes', '; '.join(notes))], ctx.guild.id, hunt_info['category_id'], channel_id=ctx.message.channel.id)
            await ctx.send('Removed last note from puzzle: {}'.format(puzzlename))
        else:
            await ctx.send('No notes to remove from puzzle: {}'.format(puzzlename))

    @commands.command(aliases=['update'])
    @commands.guild_only()
    async def update_nexus(self,ctx,*,query=None):
        """ update nexus row by flag of column name """

        hunt_info = await self.get_hunt_db_info(ctx)

        if not query:
            await ctx.send('`!update [-name=<>] [-priority=<>] [-notes=<>] [-is-meta=<true|false>]` in appropriate channel')
            return

        # get dict of fields to be changed
        query = query.split('-')
        updatedict = {}
        for item in query:
            try:
                quer = item.split('=')
                updatedict[quer[0].lower()] = quer[1]
            except:
                continue

        # fetch nexus data and sort headings
        nexus_url = self.nexus_get_url(hunt_info)
        if not nexus_url:
            return
        nexussheet = self.nexus_get_sheet(nexus_url)
        data_all = nexussheet.get_all_values()
        headings = data_all[0]
        lib = self.nexus_sort_columns(headings)

        # select row of current channel
        # 1) assume command was run in correct channel
        # 2) assume channel ID exists in nexus 
        data_id = [item[lib['Channel ID'][0]] for item in data_all]
        row_select = data_id.index(str(ctx.channel.id))+1

        # update requested columns/fields
        puzzlename = data_all[row_select-1][lib['Puzzle Name'][0]]
        db_update_data = []
        for item in updatedict:
            # TODO add this back and make sure the db reflects it
            # if item == 'round':
            #    col_select = lib['Round'][0]+1
            #    nexussheet.update_cell(row_select, col_select, updatedict[item])
            #    await ctx.send('Updated column Round for puzzle: {}'.format(puzzlename))
            # if item == 'number':
            #    col_select = lib['Number'][0]+1
            #    nexussheet.update_cell(row_select, col_select, updatedict[item])
            #    await ctx.send('Updated column Number for puzzle: {}'.format(puzzlename))
            if item == 'name':
                col_select = lib['Puzzle Name'][0]+1
                nexussheet.update_cell(row_select, col_select, updatedict[item])
                db_update_data.append((item, updatedict[item]))
                await self.channel_rename(ctx,ctx.channel,updatedict[item])
                await ctx.send('Updated column Name for puzzle: {}'.format(puzzlename))
            elif item == 'priority':
                col_select = lib['Priority'][0]+1
                nexussheet.update_cell(row_select, col_select, updatedict[item].title())
                db_update_data.append((item, updatedict[item]))
                await ctx.send('Updated column Priority for puzzle: {}'.format(puzzlename))
            elif item == 'notes':
                col_select = lib['Notes'][0]+1
                nexussheet.update_cell(row_select, col_select, updatedict[item])
                db_update_data.append((item, updatedict[item]))
                await ctx.send('Updated column Notes for puzzle: {}'.format(puzzlename))
            elif item == 'meta' or item == 'ismeta':
                col_select = lib['Number'][0] + 1
                if updatedict[item].lower() == 'true' or updatedict[item].lower() == 't':
                    is_meta = True
                else:
                    is_meta = False
                nexussheet.update_cell(row_select, col_select, 'M' if is_meta else '')
                db_update_data.append(('is_meta', is_meta))
                await ctx.send('Updated column Is Meta for puzzle: {}'.format(puzzlename))
            else:
                await ctx.send('Check key name. Column {} not updateable via bot.'.format(item))
        DBase(ctx).puzzle_update_row(db_update_data, ctx.guild.id, hunt_info['category_id'], channel_id=ctx.message.channel.id)


    @commands.command(aliases=['move', 'moveto'])
    @commands.guild_only()
    async def move_puzzle_to(self, ctx, *, query=None):
        hunt_info = await self.get_hunt_db_info(ctx)

        if not self.is_bighunt(hunt_info):
            await ctx.send("This command is only available in bighunt mode.")
            return

        if not query:
            await ctx.send('`!moveto <round name or marker>`')
            return

        round_info = DBase(ctx).round_get_row(ctx.guild.id, None, query.strip(), query.strip())
        await ctx.message.channel.move(beginning=True, offset=1, category=ctx.guild.get_channel(round_info['category_id']))
        DBase(ctx).puzzle_update_row([('round_id', round_info['id'])], ctx.guild.id, hunt_info['category_id'],
                                     channel_id=ctx.message.channel.id)

        await ctx.send('Moved puzzle <#{}> to round: `{} {}`'.format(ctx.message.channel.id,
                                                                     round_info['marker'], round_info['name']))

    @commands.command(aliases=['feeders'])
    @commands.guild_only()
    async def puzzle_feeders(self, ctx, *, query=None):
        hunt_info = await self.get_hunt_db_info(ctx)
        puzzle_info = self.get_puzzle_db_info(ctx, hunt_info['category_id'])
        if not puzzle_info['is_meta']:
            await ctx.send('`{}` is not a meta!'.format(puzzle_info['name']))
            return

        if query is None or query == 'list':
            embed = discord.Embed(
                title='Feeders for ' + puzzle_info['name'],
                colour=discord.Colour.dark_green()
            )
            ret = ''
            feeders = DBase(ctx).puzzle_get_feeders(ctx.guild.id, hunt_info['category_id'], channel_id=ctx.message.channel.id)
            for n in range(0, len(feeders)):
                ret += '<#' + str(feeders[n]['channel_id']) + '>' + (' (' + feeders[n]['answer'] + ')' if feeders[n]['answer'] is not None else '') + '\n'
            embed.add_field(name='', value=ret, inline=False)
            await ctx.send(embed=embed)
        elif query.startswith('add '):
            lines = query.splitlines()
            lines[0] = lines[0][4:]
            db_update_data = []
            for line in lines:
                db_update_data.append((puzzle_info['id'], line))
            DBase(ctx).puzzle_feeders_insert_rows(db_update_data, ctx.guild.id, hunt_info['category_id'])
            await ctx.send('Added feeders to puzzle: `{}`'.format(puzzle_info['name']))
        else:
            await ctx.send('Usage: `!feeders list` or `!feeders add <feeders, separated by newlines>`')


    @commands.command(aliases=['check','checksetup'])
    @commands.guild_only()
    async def hunt_setup(self,ctx):
        """
        This awful sequence of checks and API calls presumably makes sure stuff won't break later
        """

        hunt_info = await self.get_hunt_db_info(ctx)

        checks = {}

        # channel category check
        category = ctx.message.channel.category.name
        checks['Category for Hunt'] = '`'+category+'`'

        # permissions check
        perms = ctx.channel.category.permissions_for(ctx.me)
        checks['Manage Messages'] = ':+1:' if perms.manage_messages else ':x:'
        checks['Manage Channels'] = ':+1:' if perms.manage_channels else ':x:'
        checks['Pin Messages'] = ':+1:' if perms.pin_messages else ':x:'
        checks['Add Reactions'] = ':+1:' if perms.add_reactions else ':x:'

        checks['Google Folder'] = '[Link]('+hunt_info['folder']+')' if 'http' in hunt_info['folder'] else hunt_info['folder']
        checks['Nexus Sheet'] = '[Link]('+hunt_info['nexus']+')' if 'http' in hunt_info['nexus'] else hunt_info['nexus']

        # nexus sheet check API call
        try:
            nexus_url = self.nexus_get_url(hunt_info)
            if not nexus_url:
                return
            nexussheet = self.nexus_get_sheet(nexus_url)
            checks['Nexus Sheet Access'] = ':+1:'
        except:
            checks['Nexus Sheet Access'] = ':x:'

        # nexus sheet check hardcoded columns
        try:
            data_all = nexussheet.get_all_values()
            headings = data_all[0]
            lib = self.nexus_sort_columns(headings)
            checks['Nexus Sheet Format'] = ':+1:'
        except:
            checks['Nexus Sheet Format'] = ':x:'

        # nexus sheet fetch puzzle template link
        try:
            template_url = data_all[1][lib['Spreadsheet Link'][0]]
            checks['Template Sheet'] = '[Link]('+template_url+')' if 'http' in template_url else template_url
        except:
            checks['Template Sheet'] = ':x:'

        # template sheet check API call
        try:
            template_key = max(template_url.split('/'),key=len)
            gclient = self.drive.gclient()
            wkbook = gclient.open_by_key(template_key)
            wkbook.sheet1
            checks['Template Sheet Access'] = ':+1:'
        except:
            checks['Template Sheet Access'] = ':x:'

        # format checks
        topic = ''
        status = ''
        for item in checks:
            topic += item+'\n'
            status += checks[item]+'\n'

        # set up embed
        embed = discord.Embed(
            title='Checks',
            colour=discord.Colour(0xfffff0),
            description='Share hunt folder with\n`'+self.drive.googledata['client_email']+'`\n')
        embed.add_field(name='Topic',value=topic,inline=True)
        embed.add_field(name='Status',value=status,inline=True)

        await ctx.send(embed=embed)

    @commands.command(aliases=['graph', 'solvegraph'])
    @commands.guild_only()
    async def generate_solve_graph(self, ctx, *, query=None):

        # fetch solve data
        hunt_info = await self.get_hunt_db_info(ctx)
        try:
            team_name = hunt_info['team_name']
        except Exception as e:
            await ctx.send(str(e))
            return
        nexus_url = self.nexus_get_url(hunt_info)
        if not nexus_url:
            return
        nexus_sheet = self.nexus_get_sheet(nexus_url)
        nexus_data = nexus_sheet.get_all_values()
        headings = nexus_data[0]
        lib = self.nexus_sort_columns(headings)
        create_times = [item[lib['Created At'][0]] for item in nexus_data[2:]]
        solve_times = [item[lib['Solved At'][0]] for item in nexus_data[2:]]

        def dt_str_to_ms(dt_str):
            try:
                return time.mktime(datetime.strptime(dt_str, '%Y-%m-%d %H:%M:%S').timetuple())
            except ValueError:
                return -1

        create_ms = list(filter(lambda h: h != -1, [dt_str_to_ms(dt_str) for dt_str in create_times]))
        hunt_start_ms = min(create_ms)

        def dt_str_to_hours(dt_str):
            solve_ms = dt_str_to_ms(dt_str)
            if solve_ms == -1:
                return -1
            return (solve_ms - hunt_start_ms) / 3600

        # generate x-axis values
        solve_hours = list(filter(lambda h: h != -1, [dt_str_to_hours(dt_str) for dt_str in solve_times]))
        solve_hours.sort()
        solve_hours.insert(0, 0.0)
        max_x = math.ceil(solve_hours[len(solve_hours) - 1] + (solve_hours[len(solve_hours) - 1] / 25))
        solve_hours.append(max_x)

        # generate the graph
        font = {
            'family': 'serif',
            'color': 'black',
            'weight': 'normal',
            'size': 16,
        }
        fig = pyplot.figure(figsize=(14, 7))
        plot = fig.subplots()
        plot.set_title(ctx.message.channel.category.name + ' Solves (' + team_name + ')', fontdict=font)
        plot.set_xlabel("Hours", fontdict=font)
        plot.set_ylabel("Solves", fontdict=font)
        if query == '-fill' or query == 'fill':
            plot.fill_between(solve_hours, list(range(0, len(solve_hours) - 1)) + [len(solve_hours) - 2], color='#e8bfff', step='post')
        plot.step(solve_hours, list(range(0, len(solve_hours) - 1)) + [len(solve_hours) - 2], color='#e8bfff', linewidth=2.5, where='post')
        plot.set_xlim(left=0.0, right=max_x)
        plot.set_ylim(bottom=0.0, top=len(create_ms))

        # send it to a byte buffer for messaging
        buf = io.BytesIO()
        fig.savefig(buf, bbox_inches='tight')
        buf.seek(0)
        await ctx.send(file=discord.File(fp=buf, filename="solve_graph.png"))

    @commands.command(aliases=['hunt', 'createhunt'])
    @commands.guild_only()
    async def create_hunt(self, ctx, *, query=None):
        """ hunt creation script to
        1) make category
        2) copy nexus and template sheets
        """

        if not query or '-folder' not in query:
            await ctx.send('Usage: `!createhunt <huntname> -folder=<folder> [-no-role] [-role=<roleid>] [-bighunt] [-bighuntpass=<bighuntpass>] [-logfeed=<logfeedid>]`')
            return False

        query_parts = query.split(' -')
        hunt_name = query_parts[0]
        no_role = False
        role_id = None
        hunt_folder = ''
        is_bighunt = False
        logfeed_id = None
        bighunt_pass = None
        for part in query_parts[1:]:
            if part.startswith('no-role'):
                no_role = True
            elif part.startswith('role'):
                role_id = part.split('=')[1]
            elif part.startswith('folder'):
                hunt_folder = part.split('=')[1]
            elif part.startswith('bighuntpassword') or part.startswith('bighuntpass') or part.startswith('bighuntpswd'):
                bighunt_pass = part.split('=')[1].strip()
            elif part.startswith('bighunt'):
                is_bighunt = True
            elif part.startswith('logfeed'):
                logfeed_id = part.split('=')[1]
        if is_bighunt and bighunt_pass is None:
            await ctx.send('Error: Bighunts must specify a bighunt password for Shardboard.')
            return False
        info_msg = await ctx.send(':orange_circle: Creating hunt `{}`...'.format(hunt_name))

        position = ctx.message.channel.category.position
        hunt_role = None
        if not no_role:
            if role_id is not None:
                hunt_role = discord.utils.get(ctx.guild.roles, id=int(role_id))
            else:
                hunt_role = await ctx.guild.create_role(name=hunt_name)
            bot_member = self.bot.user
            overwrites = {
                ctx.guild.default_role: discord.PermissionOverwrite(read_messages=False, connect=False),
                hunt_role: discord.PermissionOverwrite(read_messages=True, send_messages=True, connect=True, speak=True),
                bot_member: discord.PermissionOverwrite(read_messages=True, send_messages=True, manage_channels=True, connect=True, manage_messages=True)
            }
            hunt_category = await ctx.guild.create_category(hunt_name, overwrites=overwrites, position=position)
            await ctx.message.author.add_roles(hunt_role)
        else:
            hunt_category = await ctx.guild.create_category(hunt_name, position=position)

        hunt_channel = await hunt_category.create_text_channel(hunt_name + '-discussion', position=0)
        await hunt_category.create_voice_channel(name=hunt_name + ' VC', position=0)

        nexus_url = self.make_hunt_nexus(hunt_name, hunt_folder)
        db = DBase(ctx)
        db.hunt_insert_row(ctx.guild.id, hunt_name, hunt_category.id, hunt_role.id if hunt_role is not None else 0, hunt_folder, nexus_url, is_bighunt, logfeed_id, bighunt_pass)

        nexus_msg = await hunt_channel.send('Nexus sheet: {}'.format(nexus_url))
        await nexus_msg.pin()

        await info_msg.edit(content=':orange_circle: Hunt created: {}'.format(hunt_channel.mention))
        return

    @commands.command(aliases=['team', 'member', 'members'])
    @commands.guild_only()
    async def team_member(self, ctx, *, query=None):
        hunt_info = await self.get_hunt_db_info(ctx)
        role = ctx.guild.get_role(await self.get_hunt_role_id(ctx, hunt_info))
        query_parts = query.split(' ')
        mode = query_parts[0]

        if mode != 'add' and mode != 'remove':
            await ctx.send('Usage: `!team <add|remove> [member1] [member2] ...')
            return
        await ctx.send('Removing members...' if mode == 'remove' else 'Adding members...')
        done_users = []
        for username in query_parts[1:]:
            user = ctx.guild.get_member_named(username)
            if user is None:
                await ctx.send('Failed to find team member with username "' + username + '"')
            else:
                if mode == 'remove':
                    await user.remove_roles(role)
                else:
                    await user.add_roles(role)
                done_users.append('<@' + str(user.id) + '>')
        if len(done_users) > 0:
            await ctx.send('Successfully ' + ('removed' if mode == 'remove' else 'added') +
                ' members ' + ', '.join(done_users) + ' ' + ('from' if mode == 'remove' else 'to') +
                ' hunt: ' + ctx.message.channel.category.name)

    @commands.command(aliases=['contacts'])
    @commands.guild_only()
    async def contact(self, ctx, *, query=None):

        hunt_info = await self.get_hunt_db_info(ctx)

        nexus_url = self.nexus_get_url(hunt_info)
        if not nexus_url:
            return
        nexus_sheet = self.nexus_get_sheet(nexus_url)
        data_all = nexus_sheet.get_all_values()
        headings = data_all[0]
        lib = self.nexus_sort_columns(headings)

        data_id = [item[lib['Channel ID'][0]] for item in data_all]
        try:
            row_select = data_id.index(str(ctx.channel.id)) + 1
        except ValueError:
            await ctx.send('This is not a puzzle channel!')
            return
        col_select = lib['Puzzle Name'][0]
        puzzle_name = data_all[row_select - 1][col_select]
        col_select = lib['Spreadsheet Link'][0]
        try:
            contact_sheet = self.drive.gclient().open_by_url(data_all[row_select - 1][col_select]).worksheet('Contact')
        except gspread.WorksheetNotFound:
            await ctx.send('Could not find the "Contact" tab in the puzzle sheet. Are you sure it\'s still there?')
            return

        contact_data = contact_sheet.get_all_values()

        if not query or query == 'list' or query.startswith('ping'):
            specified = []
            joined_voice = []
            for i in range(1, len(contact_data)):
                if contact_data[i][0] != '':
                    specified.append(contact_data[i][0])
                if contact_data[i][1] != '':
                    joined_voice.append(contact_data[i][1])
            if not query or query == 'list':
                embed = discord.Embed(
                    title='Contacts for Puzzle: ' + puzzle_name,
                    colour=discord.Colour.teal()
                )
                embed.add_field(
                    name='Specified Contacts',
                    value='\n'.join(specified) if len(specified) > 0 else '-',
                    inline=False
                )
                embed.add_field(
                    name='Joined the Voice Channel',
                    value='\n'.join(joined_voice) if len(joined_voice) > 0 else '-',
                    inline=False
                )
                await ctx.send(embed=embed)
                return
            elif query == 'ping':
                if len(specified) > 0:
                    await ctx.send('Pinging ' + ', '.join(specified) + ' for help with puzzle: {}'.format(ctx.channel.mention))
                else:
                    await ctx.send('No users are specified contacts for this puzzle. :pensive:')
                return
            elif query == 'ping all':
                contacts = specified + joined_voice
                if len(contacts) > 0:
                    await ctx.send('Pinging ' + ', '.join(specified + joined_voice) + ' for help with puzzle: {}'.format(ctx.channel.mention))
                else:
                    await ctx.send('No users are specified contacts or have joined the voice channel for this puzzle. :pensive:')
                return

        if query.startswith('add'):
            users = [item[0] for item in contact_data]
            if query == 'add':
                try:
                    users.index(ctx.message.author.mention)
                except ValueError:
                    row = len(contact_data) + 1
                    contact_sheet.update_cell(row, 1, ctx.message.author.mention)
            else:
                additions = query.split(' ')
                sheet_additions = []
                for i in range(0, len(additions)):
                    try:
                        users.index(additions[i])
                    except ValueError:
                        sheet_additions.append([additions[i]])
                start_row = len(contact_data) + 1
                end_row = start_row + len(sheet_additions) - 1
                contact_sheet.update('A' + str(start_row) + ':A' + str(end_row), sheet_additions)
            await ctx.send('Added users to contacts!')
            return


    @commands.command(aliases=['delete', 'rmp'])
    @commands.guild_only()
    async def remove_puzzle(self, ctx, *, query=None):

        hunt_info = await self.get_hunt_db_info(ctx)

        nexus_url = self.nexus_get_url(hunt_info)
        if not nexus_url:
            return
        nexus_sheet = self.nexus_get_sheet(nexus_url)
        data_all = nexus_sheet.get_all_values()
        headings = data_all[0]
        lib = self.nexus_sort_columns(headings)

        data_id = [item[lib['Channel ID'][0]] for item in data_all]
        try:
            row_select = data_id.index(str(ctx.channel.id)) + 1
        except ValueError:
            await ctx.send('This is not a puzzle channel!')
            return

        if not query or query != 'doit':
            await ctx.send('You are about to delete the puzzle {}. This will remove this channel and the puzzle spreadhseet, and delete the puzzle from the nexus. Type `!rmp doit` to continue.'.format(ctx.channel.mention))
        else:
            await ctx.send('Deleting puzzle {}...'.format(ctx.channel.mention))
            col_select = lib['Spreadsheet Link'][0]
            sheet_link = data_all[row_select - 1][col_select]
            sheet_id = max(sheet_link.split('/'), key=len)
            sheet_id = sheet_id.split('?')[0]
            gclient = self.drive.gclient()
            gclient.del_spreadsheet(sheet_id)
            nexus_sheet.delete_row(row_select)
            if self.is_bighunt(hunt_info):
                try:
                    await discord.utils.get(ctx.guild.channels, id=int(data_all[row_select - 1][lib['Voice Channel ID'][0]])).delete()
                except AttributeError:
                    pass
            await ctx.channel.delete()

    @commands.command(aliases=['watch'])
    @commands.has_role('organiser')
    @commands.guild_only()
    async def start_hunt_watch(self, ctx):
        # todo option to stop instead of start watching
        name = (await self.get_hunt_db_info(ctx))['name']
        for task in asyncio.all_tasks():
            if task.get_name() == 'watch_' + name:
                await ctx.send('Already watching database for hunt: ' + name)
                return
        asyncio.Task(self.watch_db(ctx), name='watch_' + name)
        await ctx.send('Success! Now watching database for hunt: ' + name)


async def setup(bot):
    await bot.add_cog(HuntCog(bot))

