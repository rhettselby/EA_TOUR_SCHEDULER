from zoneinfo import ZoneInfo
from celery import shared_task
from datetime import datetime
from datetime import timezone
import time
import os
import shutil
import subprocess
import tempfile
from bs4 import BeautifulSoup
import pytz
from selenium import webdriver
from selenium.webdriver.chrome.service import Service
from webdriver_manager.chrome import ChromeDriverManager
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.common.by import By
from selenium.webdriver.chrome.options import Options
from dotenv import load_dotenv
load_dotenv()
from .models import Guest, Tour
from . import chrome_cleanup
from gsheets.services import update_sheet
USERNAME = os.environ.get('BOOKED_USERNAME')
PASSWORD = os.environ.get('BOOKED_PASSWORD')
import litellm

TRANSIENT_LLM_ERRORS = (
    litellm.InternalServerError,      # 500s, including 529 "overloaded"
    litellm.ServiceUnavailableError,  # 503
    litellm.RateLimitError,           # 429
    litellm.Timeout,
    litellm.APIConnectionError,
)
#Ai Agent
from agents.utils import run_agent
import asyncio
#In the container CHROMEDRIVER_PATH points at a driver pinned at build time to
#the Chrome in the image (see Dockerfile), so the two can never drift apart.
#webdriver-manager is only the local-dev fallback, and it is resolved lazily so
#a slow or failed download cannot take down worker startup.
_CHROME_DRIVER_PATH = None


def get_chrome_driver_path():
    global _CHROME_DRIVER_PATH
    if _CHROME_DRIVER_PATH is None:
        pinned = os.environ.get("CHROMEDRIVER_PATH")
        if pinned and os.path.exists(pinned):
            _CHROME_DRIVER_PATH = pinned
        else:
            _CHROME_DRIVER_PATH = ChromeDriverManager().install()
    return _CHROME_DRIVER_PATH

from django.utils import timezone as dj_timezone 


from twilio.rest import Client

quarter_start = os.environ.get('QUARTER_START_DATE')


####Automatic Texts sent by Twilio #####

DOT_NUMBERS = ['+18052456513']

def send_text(start_dt, group_tour):

    account_sid = os.environ["TWILIO_ACCOUNT_SID"]
    auth_token  = os.environ["TWILIO_AUTH_TOKEN"]

    pst_dt = start_dt.astimezone(ZoneInfo("America/Los_Angeles"))
    time_str = pst_dt.strftime('%a %b %d at %I:%M %p %Z')

   
    client = Client(account_sid, auth_token)

    for number in DOT_NUMBERS:
        print(f"sending message to {number}")
        try:
            body=f"New group tour added to schedule" if group_tour else f"New tour added to schedule"
            body += f" at {time_str}"
            message = client.messages.create(
                body=body,
                from_="+16562700475", 
                to=number,
            )
            print(message.sid)

        except Exception as e:
            print(f"failed to send message, error: {e}")

##### Cancellation Function #####
def cancellations_api(events):
    try:
        active_guests = Guest.objects.exclude(past_event=True)
        count = 0
        for guest in active_guests:
            if guest.event_id not in events:

                #check if tour exists for this guest
                tour = guest.tour
                if not tour:
                    print(f"Tour not found for {guest.guest_name}")
                    continue
                
                #logic to fix same day cancellations bug (compares using UTC)
                start_dt = tour.start_dt
                if start_dt < dj_timezone.now():
                    print(f"Unable to cancell past event for {tour.guest_name}")
                    continue

                #remove guest from tour
                names = tour.guest_name
                if guest.guest_name in tour.guest_name:
                    names.remove(guest.guest_name)
                    print(f"removed {guest.guest_name} from tour {tour.event_id}")
                tour.guest_name = names

                #No other guests in tour
                if not names:  
                    print(f"Tour {tour.event_id} cancelled")      
                    #call notficy cancellation async
                    pst = pytz.timezone('America/Los_Angeles')
                    start_dt_pst = start_dt.astimezone(pst)
                    week_day = start_dt_pst.strftime("%A")
                    time_str = start_dt_pst.strftime("%-I:%M %p")
                    notify_cancellation.delay(tour.event_id, guest.guest_name, time_str, tour.week_number, week_day)
                    asyncio.run(update_sheet(start_dt, tour.group_tour, True))
                    count += 1
                    tour.delete()
                else:
                    tour.save()
                
                guest.delete()

        print (f"{count} tours cancelled")

    except Exception as e:
        print(f"Error cancelling tour: {e}")
        


@shared_task
def notify_cancellation(event_id, guest_name, time_str, week_number, week_day):

    query = f"""Notify guides that tour {event_id} at {time_str} on {week_day} during week {week_number} has been cancelled for {guest_name}. Please
    handle this cancellation by delegating to the cancellation agent and providing the event_id, time, week number, guest name, and week day.
    """
    asyncio.run(run_agent(query, event_id))
    

def scrape_guest_details(driver, resid):
    try:
        url = f"https://tours.engineering.ucla.edu/Web/reservation/?rn={resid}"
        driver.get(url)
        WebDriverWait(driver, 20).until(
            EC.presence_of_element_located((By.ID, "reservation-attributes-list"))
        )
        def get_val(selector, by=By.CSS_SELECTOR):
            try:
                return driver.find_element(by, selector).get_attribute("value") or ''
            except:
                return ''
        return {
            "contact_name": get_val("#attribute-5"),
            "group_name": get_val("#attribute-1"),
            "cell_number": get_val("#attribute-2"),
            "purpose_of_visit": get_val("input[name='psiattribute[8]']"),
            "major_of_interest": get_val("#attribute-6"),
            "questions_comments": get_val("#attribute-7"),
        }
    except Exception as e:
        print(f"Failed to scrape details for {resid}: {e}")
        return {}


####Webscraper Function

#A scrape normally takes a minute or two. The soft limit raises inside the task
#so the finally block still shuts Chrome down; the hard limit kills the worker
#child if even that hangs, and the next run's stale-process sweep collects
#whatever it left behind.
SCRAPER_SOFT_TIME_LIMIT = 10 * 60
SCRAPER_TIME_LIMIT = 15 * 60


@shared_task(soft_time_limit=SCRAPER_SOFT_TIME_LIMIT, time_limit=SCRAPER_TIME_LIMIT)
def TourScraper():
    driver = None
    service = None
    profile_dir = None
    try:
        #Chrome left running by an earlier scrape that was killed before cleanup
        stale = chrome_cleanup.kill_stale_chrome(max_age=SCRAPER_TIME_LIMIT)
        if stale:
            print(f"killed {stale} chrome processes left over from earlier scrapes")
        chrome_cleanup.remove_stale_profiles(max_age=SCRAPER_TIME_LIMIT)

        OASA_website = 'https://tours.engineering.ucla.edu/Web/index.php?redirect='

        options = Options()
        options.add_argument("--headless")
        options.add_argument("--no-sandbox")
        options.add_argument("--disable-dev-shm-usage")
        options.add_argument("--disable-gpu")
        options.add_argument("--disable-extensions")
        options.add_argument("--window-size=1920,1080")
        options.add_argument("--disable-software-rasterizer")
        options.add_argument("--disable-crash-reporter")
        options.binary_location = os.environ.get("CHROME_BIN", "/usr/bin/google-chrome")

        #fresh profile per run: a profile left behind by a killed run makes
        #Chrome exit during startup, and stale ones pile up in /tmp
        profile_dir = tempfile.mkdtemp(prefix=chrome_cleanup.PROFILE_PREFIX)
        options.add_argument(f"--user-data-dir={profile_dir}")

        #send the chromedriver log to the container's stdout so the reason
        #Chrome died shows up in the logs instead of just "Chrome instance exited"
        service_args = []
        if os.environ.get("CHROMEDRIVER_VERBOSE", "1") != "0":
            service_args.append("--verbose")

        service = Service(
            get_chrome_driver_path(),
            service_args=service_args,
            log_output=subprocess.STDOUT,
            #own session, so every Chrome process this run starts can be found
            #and killed after quit()
            popen_kw={"start_new_session": True},
        )
        driver = webdriver.Chrome(service=service, options=options)
        driver.set_page_load_timeout(60)
        driver.get(OASA_website)

        for char in USERNAME:
            driver.find_element(By.ID, "email").send_keys(char)
            time.sleep(.05)
        for char in PASSWORD:
            driver.find_element(By.ID, "password").send_keys(char)
            time.sleep(.05)

        button = driver.find_element(By.XPATH, "//button[@type='submit']")
        driver.execute_script("arguments[0].click();", button)

        print("waiting to sign in")
        try:
            WebDriverWait(driver, 30).until(
                EC.presence_of_element_located((By.ID, "announcements-dashboard"))
            )
        except:
            print("TIMEOUT - current URL:", driver.current_url)
            print("PAGE SOURCE:", driver.page_source[:1000])
            return

        tour_schedule_website = 'https://tours.engineering.ucla.edu/Web/schedule.php?dv=7'
        driver.get(tour_schedule_website)

        WebDriverWait(driver, 30).until(
            EC.presence_of_element_located((By.CLASS_NAME, "event"))
        )

        current_week_html = driver.page_source
        print("loaded html")

        soup = BeautifulSoup(current_week_html, 'lxml')
        tours = [e for e in soup.find_all('div', class_="reserved") if 'past' not in e.get('class', [])]
        group_tours = [e for e in soup.find_all('div', class_="unreservable") if 'past' not in e.get('class', []) and 'Group Tour' in e.get_text(strip=True)]
        events = tours + group_tours

        print("retrieved tours")
        result = {}
        for event in events:
            if event.get("data-start"):
                start_ts = int(event.get("data-start"))
                end_ts = int(event.get("data-end"))
                start_dt = datetime.fromtimestamp(start_ts, tz=timezone.utc)
                end_dt = datetime.fromtimestamp(end_ts, tz=timezone.utc)
                resid = event.get('data-resid')
                event_id = f"{resid}_{start_ts}"
                group_tour = 'Group Tour' in event.get_text(strip=True)
                guest_name = event.get_text(strip=True)
                if group_tour:
                    event_id = f"Group_tour_at_{start_ts}"
                    resid = None
                    guest_name = 'Group Tour'
                

                existing = next((id for id, info in result.items() if info[0] == start_dt and info[4] == guest_name), None)

                #tour already found
                if event_id in result:
                    result[event_id][2] += 1
                #same time + guest name as existing tour
                elif existing:
                    result[existing][2] += 1
                #found new tour
                else:
                    result[event_id] = [start_dt, end_dt, 1, group_tour, guest_name, resid]

        guest_count = 0
        tour_count = 0
        quarter_start_dt = datetime.strptime(quarter_start, '%Y-%m-%d').replace(tzinfo=timezone.utc)
        for event_id, info in result.items():
            try:
                days = (info[0] - quarter_start_dt).days
                week = days // 7 + 1

                guest, created_guest = Guest.objects.get_or_create(
                    event_id=event_id,
                    defaults={
                        "start_dt": info[0],
                        "end_dt": info[1],
                        "number_of_guests": info[2],
                        "group_tour": info[3],
                        "guest_name": info[4],
                        "week_number": week,
                        "tour": None,
                    }
                )
                # New Guest Created
                if created_guest:
                    guest_count += 1

                    # Scrape family details for non-group tours
                    resid = info[5]
                    details = {}
                    if resid:
                        details = scrape_guest_details(driver, resid)
                        for field, value in details.items():
                            setattr(guest, field, value)

                    tour, created_tour = Tour.objects.get_or_create(
                        start_dt=info[0],
                        defaults={
                            "event_id": event_id,
                            "end_dt": info[1],
                            "number_of_guests": info[2],
                            "group_tour": info[3],
                            "guest_name": [info[4]],
                            "week_number": week,
                        }
                    )

                    # Tour already exists, add new Guest to tour
                    if not created_tour:
                        if info[4] not in tour.guest_name:
                            tour.guest_name.append(info[4])
                        tour.number_of_guests += info[2]
                        tour.save()

                    # New Tour created
                    else:
                        tour_count += 1
                        if not info[3]:
                            run_agent_celery.delay(event_id, week, details.get('major_of_interest', ''), details.get('contact_name', ''), details.get('cell_number', ''))
                        try:
                            asyncio.run(update_sheet(info[0], info[3], False))
                        except Exception as e:
                            print(f"Failed to update google sheet for tour: {info[4]}")
                        #send_text(info[0], info[3])

                    guest.tour = tour
                    guest.save()

            except Exception as e:
                print(f"failed to process event {event_id} ({info[4]}), error: {e}")

        print(f"{guest_count} new guests, {tour_count} new tours.")
        try:
            cancellations_api(result.keys())
        except Exception as e:
            print(f"Failed to check for cancelled events: {e}")

    #ensure driver always quits
    finally:
        if driver is not None:
            try:
                driver.quit()
            except Exception as e:
                print(f"driver.quit() failed: {e}")
        #quit() closes the browser, but helper processes can outlive it, and in
        #the worker container nothing else will ever clean them up
        process = getattr(service, "process", None)
        if process is not None:
            leftover = chrome_cleanup.kill_session(process.pid)
            if leftover:
                print(f"killed {leftover} chrome processes still running after quit()")
        if profile_dir:
            shutil.rmtree(profile_dir, ignore_errors=True)

@shared_task(
    autoretry_for=TRANSIENT_LLM_ERRORS,
    retry_backoff=30,
    retry_backoff_max=600,
    retry_jitter=True,
    max_retries=5,
)
def run_agent_celery(event_id, week, major_of_interest, contact_name, cell_number):

    try:
    
        tour = Tour.objects.get(event_id=event_id)
        if tour.status != "unassigned":
            return
        
        #convert to PST
        pst = ZoneInfo("America/Los_Angeles")
        start_dt_pst = tour.start_dt.astimezone(pst)
        time_str = start_dt_pst.strftime("%-I:%M %p")

        #extract day + hour
        week_day = start_dt_pst.strftime('%A')
        

        query = f"""
        Handle this incoming tour with week_day: {week_day}, date: {start_dt_pst.strftime("%-m/%-d")}, time: {time_str}, week_number: {week}, event_id: {event_id}, and status: unassigned. 
        The guest has the following major of interest: {major_of_interest}, contact name: {contact_name}, and cell number: {cell_number} .
        Delegate work to slack_agent
        """

        asyncio.run(run_agent(query, event_id))
    
    except Exception as e:
        print(f"Error during run_agent_celery task: {str(e)}")
        raise



@shared_task
def mark_past_tours():
    now = datetime.now(tz=timezone.utc)
    guest_count = Guest.objects.filter(past_event=False, start_dt__lt=now).update(past_event=True)
    tour_count = Tour.objects.exclude(status="past_event").filter(start_dt__lt=now).update(status="past_event")

    #print(f"{guest_count} guests and {tour_count} tours updated to past events")

    

