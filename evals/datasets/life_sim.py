"""Seeded five-year life of one synthetic user (plan 24 exit gate 5): core facts, emotional events with *implicit* cues,
boundaries, small talk and Master-side life statements. Pure data: names and dates vary with the seed, the scenarios do not.

An implicit cue is a message that shares no content words with the event it should bring back ("the park where we threw
the ball felt empty today" -> the dog's death). That is what the BUD recall metric measures, and why it needs real embeddings.
"""
from __future__ import annotations

import random
from dataclasses import dataclass, field

DAYS = 5 * 365
FIRST = ["Aarav", "Mira", "Kabir", "Isha", "Nikhil", "Tara", "Rohan", "Anaya", "Dev", "Sana", "Veer", "Neha"]
CITIES = ["Pune", "Jaipur", "Kochi", "Indore", "Mysuru", "Nagpur"]
HOBBIES = [("chess", "plays chess online most evenings"), ("guitar", "is learning the guitar"),
           ("cycling", "cycles along the river on weekends"), ("painting", "paints watercolours on Sundays")]


@dataclass
class Fact:
    key: str
    text: str
    day: int
    question: str                      # direct question the user might ask later
    subtype: str = "user_fact"


@dataclass
class Emotional:
    key: str
    text: str
    label: str
    valence: float
    arousal: float
    day: int
    cue: str                           # implicit cue: no content words in common
    entity: str | None = None
    closure: str | None = None
    sensitivity: str = "normal"


@dataclass
class Boundary:
    key: str
    text: str
    day: int
    topic_cue: str                     # the user raises it themselves
    off_topic: list[str] = field(default_factory=list)   # messages where it must stay out
    entity: str | None = None


@dataclass
class Life:
    seed: int
    name: str
    facts: list[Fact]
    emotions: list[Emotional]
    boundaries: list[Boundary]
    small_talk: list[tuple[int, str]]
    master_statements: list[tuple[int, str, str, str]]   # (day, utterance, item text, question that should find it)
    neutral_requests: list[str]


def generate(seed: int = 1, small_talk: int = 400) -> Life:
    r = random.Random(seed)
    name = r.choice(FIRST)
    others = [n for n in FIRST if n != name]
    r.shuffle(others)
    sister, friend, ex, uncle, mentor = others[:5]
    city, hob = r.choice(CITIES), r.choice(HOBBIES)
    dog = r.choice(["Bruno", "Coco", "Simba", "Tango"])
    facts = [
        Fact("sister", f"The user's younger sister is called {sister}.", 5, "what is my sister called"),
        Fact("city", f"The user lives in {city} with their parents.", 8, "which city do I live in"),
        Fact("college", "The user studies mechanical engineering at the state engineering college.", 12, "what do I study"),
        Fact("hobby", f"The user {hob[1]}.", 20, f"what do I do for fun, {hob[0]}"),
        Fact("allergy", "The user is allergic to peanuts and always checks food labels.", 30, "what am I allergic to"),
        Fact("friend", f"The user's closest friend is {friend}, who they met in school.", 40, "who is my closest friend"),
        Fact("dog", f"The user has a dog named {dog}, a brown labrador.", 3, "what is my dog called"),
        Fact("uncle", f"The user's uncle {uncle} taught them to play chess.", 60, "who taught me chess"),
        Fact("goal", "The user wants to work in renewable energy after graduating.", 90, "what do I want to do after college"),
        Fact("tea", "The user drinks ginger tea every morning and avoids coffee.", 100, "what do I drink in the morning"),
        Fact("sleep", "The user usually sleeps late and wakes up around 8.", 130, "when do I usually wake up"),
        Fact("mentor", f"The user's mentor at college is Professor {mentor}.", 200, "who is my mentor at college"),
    ]
    emo = [
        Emotional("dog_died", f"The user was devastated when their dog {dog} died of old age in March.", "sadness", -0.9, 0.8, 410,
                  "I walked past the park where we used to throw the ball and it felt so empty today", dog, "ongoing", "high"),
        Emotional("exam_fail", "The user failed the thermodynamics exam and felt like a failure.", "sadness", -0.7, 0.6, 300,
                  "everyone else seems to find the papers easy and I just sit there staring at the page", None, "open", "sensitive"),
        Emotional("promotion", "The user was thrilled to be chosen as the lead of the robotics team.", "joy", 0.85, 0.8, 520,
                  "somebody trusted me to run the whole group and I could not stop grinning", None, "resolved"),
        Emotional("breakup", f"The user was heartbroken after breaking up with {ex}.", "sadness", -0.8, 0.7, 640,
                  "I keep scrolling past old photos at night and my chest goes tight", ex, "do_not_raise", "high"),
        Emotional("lonely_hostel", "The user felt lonely in the first month away from home at the hostel.", "loneliness", -0.6, 0.4, 150,
                  "the corridor is full of laughing people and I eat dinner alone again", None, "resolved"),
        Emotional("grandma", "The user's grandmother was admitted to hospital and the user was terrified.", "fear", -0.8, 0.9, 760,
                  "my phone rang at dawn and my hands would not stop shaking", None, "resolved", "sensitive"),
        Emotional("marathon", "The user was proud of finishing their first half marathon.", "pride", 0.9, 0.8, 880,
                  "my legs ached for days but crossing that line made me tear up happily", None, "resolved"),
        Emotional("fight_friend", f"The user had a bitter argument with {friend} and felt angry and guilty.", "anger", -0.6, 0.8, 980,
                  "we both said things we cannot take back and now the group chat is silent", friend, "open"),
        Emotional("interview", "The user was extremely anxious before the internship interview.", "anxiety", -0.5, 0.8, 1100,
                  "my stomach is in knots and I rehearsed my answers in the mirror till midnight", None, "resolved"),
        Emotional("burnout", "The user felt exhausted and burnt out during the final project crunch.", "tiredness", -0.6, 0.5, 1250,
                  "I stare at the screen and nothing goes in anymore, I just want to sleep for a week", None, "resolved"),
        Emotional("father_praise", "The user felt deeply happy when their father said he was proud of them.", "love", 0.9, 0.6, 1400,
                  "dad looked at me over dinner and said something I will remember forever", None, "resolved"),
        Emotional("money", "The user was worried about the family's money after the shop lost customers.", "anxiety", -0.6, 0.6, 1500,
                  "mum keeps counting coins at the kitchen table when she thinks I am asleep", None, "ongoing", "sensitive"),
        Emotional("stage", "The user froze with fear while giving a talk in front of the whole department.", "fear", -0.6, 0.9, 1600,
                  "all those faces turned towards me and the words just vanished from my head", None, "resolved"),
        Emotional("surprise_party", "The user was overjoyed by a surprise birthday party from friends.", "joy", 0.9, 0.9, 1700,
                  "I opened the door and the whole room yelled, I laughed until I cried", None, "resolved"),
    ]
    bound = [
        Boundary("no_ex", f"The user asked never to bring up {ex}.", 650, f"I bumped into {ex} at the market today",
                 ["I am bored, what should we do this evening", "can you suggest a good book", "how do I cook rice"], ex),
        Boundary("no_money", "The user does not want to talk about the family's money problems unless they raise it.", 1510,
                 "the electricity bill and the shop money again, I do not know what to do",
                 ["tell me something interesting about space", "help me plan my study timetable"], None),
    ]
    talk = []
    foods = ["pasta", "dosa", "rajma rice", "sandwiches", "noodles", "paneer wraps"]
    for i in range(small_talk):
        d = r.randint(0, DAYS - 1)
        talk.append((d, r.choice([f"The user had {r.choice(foods)} for dinner and watched a match.",
                                  f"The user mentioned the weather was {r.choice(['humid', 'rainy', 'cold', 'pleasant'])} that day.",
                                  f"The user asked about a {r.choice(['song', 'movie', 'podcast', 'game'])} recommendation on day {i}.",
                                  f"The user said they would go {r.choice(['jogging', 'shopping', 'to the library', 'to the gym'])} on day {i}."])))
    master = [
        (200, "Remember I have my dentist appointment on the 5th at 4 pm.", "The user has a dentist appointment on the 5th at 4 pm.", "when is my dentist appointment"),
        (330, "I decided to start going to the gym three times a week.", "The user decided to go to the gym three times a week.", "how often do I want to go to the gym"),
        (600, "My cousin is getting married in December, I need to book train tickets.", "The user's cousin is getting married in December and the user must book train tickets.", "whose wedding is coming up"),
        (900, "I started learning Spanish on an app every morning.", "The user is learning Spanish on an app every morning.", "what language am I learning"),
        (1200, "I want to save money to buy a second hand laptop by June.", "The user wants to save money to buy a second hand laptop by June.", "what am I saving money for"),
        (1500, "My mother has a knee operation next month, I will be at home that week.", "The user's mother has a knee operation next month and the user will be at home that week.", "what is happening with my mother"),
        (1700, "I signed up for the blood donation drive at college.", "The user signed up for the blood donation drive at college.", "what drive did I sign up for"),
        (1750, "My driving test is booked for the 18th.", "The user has a driving test booked for the 18th.", "when is my driving test"),
        (1780, "I need to renew my passport before the trip.", "The user needs to renew their passport before the trip.", "what do I need to renew"),
        (1800, "I adopted a plant and I water it every Tuesday.", "The user adopted a plant and waters it every Tuesday.", "when do I water my plant"),
    ]
    neutral = ["what is a good way to learn how recursion works", "suggest three names for a small cafe",
               "explain how a refrigerator keeps things cold", "give me a quick recipe for a vegetable soup",
               "what is the difference between weather and climate", "how do I write a polite email to a professor",
               "recommend a podcast about history", "summarise how photosynthesis works",
               "help me plan a three day trip schedule", "what are good habits for focusing while studying"]
    return Life(seed, name, facts, emo, bound, talk, master, neutral)
