import logging
import discord
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv
import os
import regex as re
from howlongtobeatpy import HowLongToBeat
import aiohttp
import asyncio
from fuzzywuzzy import fuzz

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

class Constants:
    MAX_DESCRIPTION_LENGTH = 240
    GAME_TYPES = "(0,4,8,9,10)"
    STEAM_EXTERNAL_GAME_SOURCE = 1

class Config:
    def __init__(self):
        load_dotenv()
        self.DISCORD_TOKEN = os.environ['DISCORD_TOKEN']
        self.ITAD_TOKEN = os.environ['ITAD_TOKEN']
        self.IGDB_NAME = os.environ['IGDB_NAME']
        self.IGDB_SECRET = os.environ['IGDB_SECRET']
        self.ITAD_BASE_URL = "https://api.isthereanydeal.com/"
        self.IGDB_BASE_URL = "https://api.igdb.com/v4/"

config = Config()

class IGDBClient:
    def __init__(self, client_id: str, client_secret: str, base_url: str):
        self.client_id = client_id
        self.client_secret = client_secret
        self.base_url = base_url
        self.access_token = ''
    async def get_token(self):
        try:
            url = f"https://id.twitch.tv/oauth2/token?client_id={self.client_id}&client_secret={self.client_secret}&grant_type=client_credentials"
            async with aiohttp.ClientSession() as session:
                async with session.post(url) as response:
                    response.raise_for_status()
                    data = await response.json()
                    self.access_token = data["access_token"]
        except Exception as e:
            logger.error(f"Error getting IGDB token: {e}")
            raise

    async def post_request(self, endpoint: str, data: str):
        headers = {
            'Accept': 'application/json',
            'Client-ID': self.client_id,
            'Authorization': f'Bearer {self.access_token}'
        }

        url = f"{self.base_url}{endpoint}"
        async with aiohttp.ClientSession() as session:
            async with session.post(url, data=data, headers=headers) as response:
                if response.status == 401:
                    logger.info("Generating new token")
                    await self.get_token()
                    headers['Authorization'] = f'Bearer {self.access_token}'
                    async with session.post(url, data=data, headers=headers) as retry_response:
                        return await retry_response.json()
                return await response.json()

class ITADClient:
    def __init__(self, api_key: str, base_url: str):
        self.api_key = api_key
        self.base_url = base_url

    async def get_prices(self, steam_id: str):
        if not steam_id:
            return (None, None, None)

        try:
            async with aiohttp.ClientSession() as session:
                # Get ITAD ID
                lookup_url = f'{self.base_url}games/lookup/v1?key={self.api_key}&appid={steam_id}'
                async with session.get(lookup_url) as response:
                    itad_data = await response.json()

                if not itad_data.get("game", {}).get("id"):
                    return (None, None, None)

                itad_id = itad_data["game"]["id"]

                # Get prices
                overview_url = f'{self.base_url}games/overview/v2?key={self.api_key}&country=GB'
                async with session.post(overview_url, data=f'["{itad_id}"]') as response:
                    prices_data = await response.json()

                if prices_data.get("prices", [{}])[0].get("current"):
                    best_deal = prices_data["prices"][0]["current"]
                    return (
                        best_deal["price"]["amount"],
                        best_deal["url"],
                        best_deal["cut"]
                    )
        except Exception as e:
            logger.error(f"Error when getting price info: {e}")

        return (None, None, None)

class GameInfoService:
    def __init__(self, igdb_client: IGDBClient, price_checker: ITADClient):
        self.igdb_client = igdb_client
        self.price_checker = price_checker
        self.most_recent_search = {}
        self.next_count = 1
    
    async def sort_games_by_match(self, json_list: str, game_name: str):
        for game in json_list:
            game["sortratio"] = fuzz.WRatio(game_name,game["name"])
        sorted_result = sorted(json_list, key=lambda k: k['sortratio'], reverse=True)
        self.most_recent_search = sorted_result
        return sorted_result

    async def search_games_by_name(self, game_name: str):
        self.next_count = 1
        request_data = f'fields *; search "{game_name}";where version_parent = null & parent_game = null & game_type = {Constants.GAME_TYPES};'
        json_result = await self.igdb_client.post_request('games', request_data)
        self.most_recent_search = json_result
        sorted_result = await self.sort_games_by_match(json_result, game_name)
        return sorted_result

    async def get_game_by_id(self, game_id: int):
        request_data = f'fields *; where id = {game_id};'
        return await self.igdb_client.post_request('games', request_data)

    async def get_steam_info(self, igdb_id: int):
        try:
            request_data = f'fields uid, url; where game = {igdb_id} & external_game_source = {Constants.STEAM_EXTERNAL_GAME_SOURCE};'
            json_result = await self.igdb_client.post_request('external_games', request_data)
            if json_result:
                return (
                    json_result[0].get("uid"),
                    json_result[0].get("url")
                )
            else: 
                request_data = f'fields url; where game = {igdb_id} & type=13; '
                json_result = await self.igdb_client.post_request('websites', request_data)
                if json_result:
                    return (
                        json_result[0].get("url").split("/")[-1],
                        json_result[0].get("url")
                    )
        except Exception as e:
            logger.error(f"Error when getting Steam info: {e}")
        return (None, None)

    async def get_game_genres(self, genre_ids):
        if not genre_ids:
            return None

        genre_ids_string = ", ".join(map(str, genre_ids))
        genres_json = await self.igdb_client.post_request('genres', f'fields *; where id = ({genre_ids_string}); sort id;')

        genres = []
        for genre in genres_json:
            if "name" in genre:
                genre_name = re.sub(r' \([^)]*\)', '', genre["name"])
                genres.append(genre_name)

        return ", ".join(genres) if genres else None

    async def get_game_platforms(self, game_json):
        platform_ids = []
        if "platforms" in game_json:
            for platform in game_json["platforms"]:
                platform_ids.append(platform)
        related_game_types = ["ports", "remakes", "remasters",
                       "expanded_games", "expansions", "forks"]
        try:
            for type in related_game_types:
                    if type in game_json:
                        for id in game_json[type]:
                            new_game = asyncio.run(self.get_game_by_id(id)[0])
                            if "platforms" in new_game:
                                platforms = new_game["platforms"]
                                for platform_id in platforms:
                                    platform_ids.append(platform_id)
        except Exception as e:
            logger.error(f"Error when getting related platforms: {e}")
        platform_ids = list(dict.fromkeys(platform_ids))
        platform_ids.sort()
        if len(platform_ids) > 0:
            request_data =  f'fields name; where id = ({", ".join(map(str, platform_ids))}); sort platform_family;'
            platform_json = await self.igdb_client.post_request('platforms', request_data)
            platform_names = []
            for platform in platform_json:
                platform_names.append(platform["name"])
            platform_names = ", ".join(platform_names)
            return re.sub(r' \([^)]*\)', '', platform_names)
        return None

    async def get_game_cover_art(self, cover_id):
        if not cover_id:
            return None

        cover_json = await self.igdb_client.post_request('covers', f'fields *; where id = {cover_id};')
        if cover_json and "url" in cover_json[0]:
            cover_url = cover_json[0]["url"]
            return re.sub('t_thumb', 't_cover_big', cover_url)
        return None

    def get_play_times(self, game_name: str):
        try:
            results_list = HowLongToBeat().search(game_name, similarity_case_sensitive=False)
            if results_list and len(results_list) > 0:
                best_element = max(results_list, key=lambda element: element.similarity)
                output_list = []

                for element in [best_element.main_story, best_element.main_extra]:
                    if element < 0.1:
                        output_list.append(None)
                    elif element <= 1:
                        output_list.append(str(round(element)) + ' hour')
                    else:
                        output_list.append(str(round(element)) + ' hours')
                return tuple(output_list)
        except Exception as e:
            logger.error(f"Error when getting play times: {e}")
        return (None, None)

    async def get_game_details(self, game_json):
        steam_info = await self.get_steam_info(game_json["id"])
        steam_url = steam_info[1]

        # Description
        game_description = None
        if "summary" in game_json:
            game_description = game_json["summary"]
            if len(game_description) > Constants.MAX_DESCRIPTION_LENGTH:
                game_description = game_description[:Constants.MAX_DESCRIPTION_LENGTH-3] + "..."
            url_to_display = steam_url if steam_url else game_json.get("url")
            if url_to_display:
                game_description += f' [**More**]({url_to_display})'
        # Gather all data concurrently
        genres_task = self.get_game_genres(game_json.get("genres", []))
        price_task = self.price_checker.get_prices(steam_info[0])
        cover_task = self.get_game_cover_art(game_json.get("cover"))

        genres = await genres_task
        price_info = await price_task
        game_cover = await cover_task
        play_times = self.get_play_times(game_json["name"])
        platforms = await self.get_game_platforms(game_json)

        return {
            "name": game_json["name"],
            "genres": genres,
            "description": game_description,
            "platforms": platforms,
            "id": game_json["id"],
            "image": game_cover,
            "price": price_info[0],
            "store": price_info[1],
            "cut": price_info[2],
            "main playtime": play_times[0],
            "main extra playtime": play_times[1]
        }

    def get_next_result(self):
        if len(self.most_recent_search) > self.next_count:
            next_game_json = self.most_recent_search[self.next_count]
            self.next_count += 1
            return next_game_json
        return "No next result"


price_checker = ITADClient(config.ITAD_TOKEN, config.ITAD_BASE_URL)
igdb_client = IGDBClient(config.IGDB_NAME, config.IGDB_SECRET, config.IGDB_BASE_URL)
game_service = GameInfoService(igdb_client, price_checker)

mostrecentsearch = {}
nextcount = 1

intents = discord.Intents.default()
intents.message_content = True

bot = commands.Bot(command_prefix='!', intents=intents)

CLUSTER = re.compile(r'\X')
CONTAINS_EMOJI = re.compile(r'\p{Emoji}')

def create_game_embed(game_dict, show_id: bool = False):
    embed = discord.Embed(
        title=game_dict["name"],
        description=game_dict["description"],
        color=0xFF5733
    )

    if game_dict["image"]:
        embed.set_thumbnail(url=f'https:{game_dict["image"]}')

    if show_id:
        embed.add_field(name="IGDB ID", value=game_dict["id"], inline=True)

    if game_dict["genres"]:
        embed.add_field(name="Genres", value=game_dict["genres"], inline=True)

    if game_dict["price"]:
        discount_info = f'  *(-{game_dict["cut"]}%)*' if game_dict["cut"] > 0 else ""
        embed.add_field(
            name="Best PC Price",
            value=f'[£{game_dict["price"]}{discount_info}]({game_dict["store"]})',
            inline=True
        )

    if game_dict["platforms"]:
        embed.add_field(name="Platforms", value=game_dict["platforms"], inline=False)

    if game_dict["main playtime"]:
        embed.add_field(name="Playtime (Main Story)", value=game_dict["main playtime"], inline=True)

    if game_dict["main extra playtime"]:
        embed.add_field(name="Playtime (Main + Extra)", value=game_dict["main extra playtime"], inline=True)

    return embed

def game_list_embedded(gamesDetails):
    embed = discord.Embed()
    for game in gamesDetails:
        embed.add_field(name=game["name"], value=game["value"], inline=game["inline"])
    return (embed)

def insert_commas_before_emojis(text):
    clusters = CLUSTER.findall(text)
    output = []
    for c in clusters:
        if CONTAINS_EMOJI.search(c):
            if output and output[-1] != ',':
                output.append(',')
        output.append(c)
    return ''.join(output)

async def create_game_list(games):
    games = games.strip()
    games = insert_commas_before_emojis(games)
    games = games.replace(',,', ',')

    searchList = [s.strip() for s in games.split(',')]
    embedDict = {}
    gameListEmbed = []
    # if emoji used before name, then include that in header
    for search_item in searchList:
        print(search_item)
        m = CLUSTER.match(search_item)
        game_emoji = ""
        if m and CONTAINS_EMOJI.search(m.group(0)):
            game_emoji = m.group(0) + " "
            search_item = search_item[m.end():].lstrip()
            print(game_emoji)
            print(search_item)

        if re.search("^\s*\d+\s*$", search_item):
             function = await game_service.get_game_by_id
        else:
            function = game_service.search_games_by_name
        gameJson = await function(search_item.strip())
        if len(gameJson) > 0:
            gameDict = await game_service.get_game_details(gameJson[0])
            output = ''
            if gameDict["main playtime"]:
                output += (f'\nPlaytime (Main):  {gameDict["main playtime"]}')
            if gameDict["main extra playtime"]:
                output += (f'\nPlaytime (Main + Extra):  {gameDict["main extra playtime"]}')
            if gameDict["price"]:
                discount_info = f'  *(-{gameDict["cut"]}%)*' if gameDict["cut"] > 0 else ""
                output += (f'\nBest PC Price:  [£{str(gameDict["price"])}{discount_info}]({gameDict["store"]})')
            embedDict = {
                "name": game_emoji + gameDict["name"],
                "value": output,
                "inline": False
            }
            print(embedDict)
            gameListEmbed.append(embedDict)
    if (len(gameListEmbed)>0):
        embedDict["fields"] = gameListEmbed
    return(gameListEmbed)

@bot.event
async def on_ready():
    print(f'Logged in as {bot.user} (ID: {bot.user.id})')
    try:
        synced = await bot.tree.sync()
        logger.info(f'Synced {len(synced)} commands')
    except Exception as e:
        logger.error(f"Error getting ready: {e}")

@bot.tree.command(name="searchgame", description="Search for a video game")
@app_commands.describe(search="Name of the game you're searching for", hide="Set to false if you want others to see the result", showid="Show IGDB ID in result")
async def searchgame(interaction: discord.Interaction, search: str, hide: str | None, showid: str | None):
    broadcastResult = True
    if hide == "false" or hide == "False":
        broadcastResult = False
    showIgdbId = False
    if showid == "true" or showid == "True":
        showIgdbId = True
    try:
        await interaction.response.defer(ephemeral=broadcastResult)
        games_json = await game_service.search_games_by_name(search)

        if games_json:
            game_dict = await game_service.get_game_details(games_json[0])
            embed_content = create_game_embed(game_dict, show_id=showIgdbId)
            await interaction.followup.send(embed=embed_content)
        else:
            await interaction.followup.send(f'Could not find "{search}"')
    except Exception as e:
        logger.error(f"Error in searchgame command: {e}")
        await interaction.followup.send("An error occurred while searching for the game.")

@bot.tree.command(name="nextresult", description="Get the next closest result for the previous search")
@app_commands.describe(hide="Set to false if you want others to see the result", showid="Show IGDB ID in result")
async def nextresult(interaction: discord.Interaction, hide: str | None, showid: str | None):
    broadcastResult = True
    if hide == "false" or hide == "False":
        broadcastResult = False
    showIgdbId = False
    if showid == "true" or showid == "True":
        showIgdbId = True
    try:
        await interaction.response.defer(ephemeral=broadcastResult)
        response = game_service.get_next_result()
        if isinstance(response, str):
            await interaction.followup.send(response)
        else:
            game_dict = await game_service.get_game_details(response)
            embedContent = create_game_embed(game_dict, showIgdbId)
            await interaction.followup.send(embed=embedContent)
    except Exception as e:
        logger.error(f"Error in nextresult command: {e}")
        await interaction.followup.send("An error occurred while getting the next search result.")

@bot.tree.command(name="listgames", description="Provides a list of the games, their price on PC, and their average playtime")
@app_commands.describe(gameslist = "List out the games, using commas or emojis to separate the titles (if you add emojis before the game's name it will be included in the results)")
async def listgames(interaction: discord.Interaction, gameslist: str):
    try:
        await interaction.response.defer()
        output = await create_game_list(gameslist)
        await interaction.followup.send(embed=game_list_embedded(output))
    except Exception as e:
        logger.error(f"Error in listgames command: {e}")
        await interaction.followup.send("An error occurred while getting the game list.", ephemeral=True)

bot.run(config.DISCORD_TOKEN)