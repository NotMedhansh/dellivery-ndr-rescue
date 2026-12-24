"""Every customer-facing sentence the agent can say, in English, Hinglish, Hindi (Devanagari) and Tamil.

The agent only ever sends these templates (filled with facts from code). The LLM never writes customer
text, so the agent cannot promise a refund, a discount or free delivery: no template contains such a
promise, and tests/test_safety.py checks that.
"""
from __future__ import annotations

import re
from datetime import date
from typing import Optional

LANGS = ("en", "hinglish", "hi", "ta")

SLOT_NAMES = {
    "en": {"morning": "morning", "afternoon": "afternoon", "evening": "evening"},
    "hinglish": {"morning": "subah", "afternoon": "dopahar", "evening": "shaam"},
    "hi": {"morning": "सुबह", "afternoon": "दोपहर", "evening": "शाम"},
    "ta": {"morning": "காலை", "afternoon": "மதியம்", "evening": "மாலை"},
}
WEEKDAY_NAMES = {
    "en": ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"],
    "hinglish": ["Somvar", "Mangalvar", "Budhvar", "Guruvar", "Shukravar", "Shanivar", "Ravivar"],
    "hi": ["सोमवार", "मंगलवार", "बुधवार", "गुरुवार", "शुक्रवार", "शनिवार", "रविवार"],
    "ta": ["திங்கள்", "செவ்வாய்", "புதன்", "வியாழன்", "வெள்ளி", "சனி", "ஞாயிறு"],
}
MONTH_NAMES = {
    "en": ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"],
    "hinglish": ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"],
    "hi": ["जनवरी", "फ़रवरी", "मार्च", "अप्रैल", "मई", "जून", "जुलाई", "अगस्त", "सितंबर", "अक्टूबर", "नवंबर", "दिसंबर"],
    "ta": ["ஜனவரி", "பிப்ரவரி", "மார்ச்", "ஏப்ரல்", "மே", "ஜூன்", "ஜூலை", "ஆகஸ்ட்", "செப்டம்பர்", "அக்டோபர்", "நவம்பர்", "டிசம்பர்"],
}
FIELD_NAMES = {
    "en": {"line1": "house/flat number and street", "landmark": "a nearby landmark", "pincode": "6-digit pincode"},
    "hinglish": {"line1": "ghar/flat number aur gali", "landmark": "paas ka landmark", "pincode": "6-digit pincode"},
    "hi": {"line1": "मकान/फ्लैट नंबर और गली", "landmark": "पास का लैंडमार्क", "pincode": "6 अंकों का पिनकोड"},
    "ta": {"line1": "வீடு/ஃபிளாட் எண் மற்றும் தெரு", "landmark": "அருகிலுள்ள அடையாளம் (landmark)", "pincode": "6 இலக்க பின்கோடு"},
}
JOIN_AND = {"en": " and ", "hinglish": " aur ", "hi": " और ", "ta": " மற்றும் "}

GREETING = {
    "friendly": {"en": "Hi {name}!", "hinglish": "Namaste {name}!", "hi": "नमस्ते {name}!", "ta": "வணக்கம் {name}!"},
    "formal": {"en": "Hello {name},", "hinglish": "Namaste {name} ji,", "hi": "नमस्ते {name} जी,", "ta": "வணக்கம் {name},"},
}

T: dict[str, dict[str, str]] = {
    "intro": {
        "en": "This is the {agent} for your {brand} order ({item}).",
        "hinglish": "Main {agent} hoon, aapke {brand} order ({item}) ke baare mein.",
        "hi": "मैं {agent} हूँ, आपके {brand} ऑर्डर ({item}) के बारे में।",
        "ta": "நான் {agent}. உங்கள் {brand} ஆர்டர் ({item}) பற்றி தொடர்பு கொள்கிறேன்.",
    },
    "open_CUSTOMER_NOT_REACHABLE": {
        "en": "We tried to deliver it but could not reach you. When should we come again? Please reply with a day (today, tomorrow or day after) and a time (morning, afternoon or evening).",
        "hinglish": "Humne delivery ki koshish ki, par aapse sampark nahi ho paya. Dobara kab aayein? Din (aaj, kal ya parso) aur samay (subah, dopahar ya shaam) bata dijiye.",
        "hi": "हमने डिलीवरी की कोशिश की, पर आपसे संपर्क नहीं हो पाया। दोबारा कब आएँ? कृपया दिन (आज, कल या परसों) और समय (सुबह, दोपहर या शाम) बताइए।",
        "ta": "நாங்கள் டெலிவரி செய்ய முயன்றோம், ஆனால் உங்களைத் தொடர்பு கொள்ள முடியவில்லை. மீண்டும் எப்போது வரலாம்? நாள் (இன்று, நாளை அல்லது நாளை மறுநாள்) மற்றும் நேரம் (காலை, மதியம் அல்லது மாலை) சொல்லுங்கள்.",
    },
    "open_ADDRESS_ISSUE": {
        "en": "Our courier could not find your address. Please send your full address: house/flat number, street or area, a nearby landmark and your 6-digit pincode.",
        "hinglish": "Courier ko aapka address nahi mila. Kripya poora address bhejiye: ghar/flat number, gali ya area, paas ka landmark aur 6-digit pincode.",
        "hi": "कूरियर को आपका पता नहीं मिला। कृपया पूरा पता भेजिए: मकान/फ्लैट नंबर, गली या इलाका, पास का लैंडमार्क और 6 अंकों का पिनकोड।",
        "ta": "கூரியரால் உங்கள் முகவரியைக் கண்டுபிடிக்க முடியவில்லை. முழு முகவரியை அனுப்புங்கள்: வீடு/ஃபிளாட் எண், தெரு அல்லது பகுதி, அருகிலுள்ள அடையாளம் (landmark) மற்றும் 6 இலக்க பின்கோடு.",
    },
    "open_FUTURE_DELIVERY_REQUESTED": {
        "en": "You asked us to deliver later. Which day and time suit you? Please reply with a day (today, tomorrow or day after) and a time (morning, afternoon or evening).",
        "hinglish": "Aapne baad mein delivery ke liye kaha tha. Kaun sa din aur samay theek rahega? Din (aaj, kal ya parso) aur samay (subah, dopahar ya shaam) bata dijiye.",
        "hi": "आपने बाद में डिलीवरी के लिए कहा था। कौन सा दिन और समय ठीक रहेगा? कृपया दिन (आज, कल या परसों) और समय (सुबह, दोपहर या शाम) बताइए।",
        "ta": "பிறகு டெலிவரி செய்யச் சொல்லியிருந்தீர்கள். எந்த நாள், எந்த நேரம் வசதி? நாள் (இன்று, நாளை அல்லது நாளை மறுநாள்) மற்றும் நேரம் (காலை, மதியம் அல்லது மாலை) சொல்லுங்கள்.",
    },
    "open_CUSTOMER_REFUSED": {
        "en": "Our courier noted that the delivery was declined. Do you still want this order? Reply YES to have it delivered again, or NO to return it to the seller.",
        "hinglish": "Courier ne bataya ki delivery lene se mana kiya gaya. Kya aapko yeh order chahiye? Dobara delivery ke liye YES likhiye, ya seller ko wapas bhejne ke liye NO.",
        "hi": "कूरियर ने बताया कि डिलीवरी लेने से मना किया गया। क्या आपको यह ऑर्डर चाहिए? दोबारा डिलीवरी के लिए YES लिखिए, या विक्रेता को वापस भेजने के लिए NO।",
        "ta": "டெலிவரி மறுக்கப்பட்டதாக கூரியர் குறிப்பிட்டுள்ளார். இந்த ஆர்டர் உங்களுக்கு வேண்டுமா? மீண்டும் டெலிவரி செய்ய YES என்று பதிலளியுங்கள்; விற்பனையாளருக்குத் திருப்பி அனுப்ப NO என்று பதிலளியுங்கள்.",
    },
    "open_COD_NOT_READY": {
        "en": "The cash amount ({amount}) was not ready at delivery. Would you like to pay online instead? Reply YES for a payment link, or tell me a day and time to bring it again with cash.",
        "hinglish": "Delivery ke samay cash ({amount}) taiyaar nahi tha. Kya aap online payment karna chahenge? Payment link ke liye YES likhiye, ya cash ke saath dobara delivery ka din aur samay bataiye.",
        "hi": "डिलीवरी के समय नकद राशि ({amount}) तैयार नहीं थी। क्या आप ऑनलाइन भुगतान करना चाहेंगे? भुगतान लिंक के लिए YES लिखिए, या नकद के साथ दोबारा डिलीवरी का दिन और समय बताइए।",
        "ta": "டெலிவரி நேரத்தில் பணம் ({amount}) தயாராக இல்லை. ஆன்லைனில் பணம் செலுத்த விரும்புகிறீர்களா? பேமெண்ட் லிங்க் பெற YES என்று பதிலளியுங்கள்; அல்லது பணத்துடன் மீண்டும் டெலிவரி செய்ய நாள் மற்றும் நேரம் சொல்லுங்கள்.",
    },
    "open_GENERIC": {
        "en": "We could not complete the delivery. When should we come again? Please reply with a day (today, tomorrow or day after) and a time (morning, afternoon or evening).",
        "hinglish": "Delivery poori nahi ho payi. Dobara kab aayein? Din (aaj, kal ya parso) aur samay (subah, dopahar ya shaam) bata dijiye.",
        "hi": "डिलीवरी पूरी नहीं हो पाई। दोबारा कब आएँ? कृपया दिन (आज, कल या परसों) और समय (सुबह, दोपहर या शाम) बताइए।",
        "ta": "டெலிவரி முடிக்க முடியவில்லை. மீண்டும் எப்போது வரலாம்? நாள் (இன்று, நாளை அல்லது நாளை மறுநாள்) மற்றும் நேரம் (காலை, மதியம் அல்லது மாலை) சொல்லுங்கள்.",
    },
    "stop_hint": {
        "en": "Reply STOP to stop these messages.",
        "hinglish": "Message band karne ke liye STOP likhiye.",
        "hi": "संदेश बंद करने के लिए STOP लिखिए।",
        "ta": "செய்திகளை நிறுத்த STOP என்று பதிலளியுங்கள்.",
    },
    "ask_day_slot": {
        "en": "Sure. Which day (today, tomorrow or day after) and which time (morning, afternoon or evening) should we deliver?",
        "hinglish": "Ji zaroor. Kaun se din (aaj, kal ya parso) aur kis samay (subah, dopahar ya shaam) delivery karein?",
        "hi": "जी ज़रूर। किस दिन (आज, कल या परसों) और किस समय (सुबह, दोपहर या शाम) डिलीवरी करें?",
        "ta": "சரி. எந்த நாள் (இன்று, நாளை அல்லது நாளை மறுநாள்), எந்த நேரம் (காலை, மதியம் அல்லது மாலை) டெலிவரி செய்யலாம்?",
    },
    "ask_slot": {
        "en": "Got it, {date}. Which time suits you: morning, afternoon or evening?",
        "hinglish": "Theek hai, {date}. Kaun sa samay theek rahega: subah, dopahar ya shaam?",
        "hi": "ठीक है, {date}। कौन सा समय ठीक रहेगा: सुबह, दोपहर या शाम?",
        "ta": "சரி, {date}. எந்த நேரம் வசதி: காலை, மதியம் அல்லது மாலை?",
    },
    "ask_day": {
        "en": "Got it, {slot}. Which day should we come? Available: {options}.",
        "hinglish": "Theek hai, {slot}. Kis din aayein? Uplabdh din: {options}.",
        "hi": "ठीक है, {slot}। किस दिन आएँ? उपलब्ध दिन: {options}।",
        "ta": "சரி, {slot}. எந்த நாள் வரலாம்? கிடைக்கும் நாட்கள்: {options}.",
    },
    "date_sunday": {
        "en": "We do not deliver on Sundays.",
        "hinglish": "Ravivar ko delivery nahi hoti.",
        "hi": "रविवार को डिलीवरी नहीं होती।",
        "ta": "ஞாயிற்றுக்கிழமை டெலிவரி இல்லை.",
    },
    "date_too_far": {
        "en": "We can only schedule a re-delivery within the next 3 days.",
        "hinglish": "Hum sirf agle 3 din ke andar dobara delivery schedule kar sakte hain.",
        "hi": "हम केवल अगले 3 दिनों के अंदर दोबारा डिलीवरी तय कर सकते हैं।",
        "ta": "அடுத்த 3 நாட்களுக்குள் மட்டுமே மீண்டும் டெலிவரி திட்டமிட முடியும்.",
    },
    "date_past": {
        "en": "That time has already passed.",
        "hinglish": "Woh samay nikal chuka hai.",
        "hi": "वह समय निकल चुका है।",
        "ta": "அந்த நேரம் கடந்துவிட்டது.",
    },
    "no_dates": {
        "en": "I cannot find a delivery date to offer right now, so I am passing this to our team. They will reply here.",
        "hinglish": "Abhi koi delivery date uplabdh nahi dikh rahi, isliye main yeh hamari team ko de raha hoon. Woh yahin reply karenge.",
        "hi": "अभी कोई डिलीवरी तारीख उपलब्ध नहीं दिख रही, इसलिए मैं यह हमारी टीम को दे रहा हूँ। वे यहीं जवाब देंगे।",
        "ta": "இப்போது வழங்கக்கூடிய டெலிவரி தேதி இல்லை; எனவே இதை எங்கள் குழுவிடம் ஒப்படைக்கிறேன். அவர்கள் இங்கே பதிலளிப்பார்கள்.",
    },
    "options": {
        "en": "Available days: {options}. Which one works?",
        "hinglish": "Uplabdh din: {options}. Kaun sa theek rahega?",
        "hi": "उपलब्ध दिन: {options}। कौन सा ठीक रहेगा?",
        "ta": "கிடைக்கும் நாட்கள்: {options}. எது வசதி?",
    },
    "confirm_reattempt": {
        "en": "To confirm: we will deliver again on {date} in the {slot}. Reply YES to confirm, or tell me what to change.",
        "hinglish": "Confirm kar lein: hum {date} ko {slot} mein dobara delivery karenge. Sahi hai toh YES likhiye, ya badlav bataiye.",
        "hi": "पुष्टि कर लें: हम {date} को {slot} में दोबारा डिलीवरी करेंगे। सही है तो YES लिखिए, या बदलाव बताइए।",
        "ta": "உறுதிப்படுத்த: {date} அன்று {slot} நேரத்தில் மீண்டும் டெலிவரி செய்வோம். சரி என்றால் YES என்று பதிலளியுங்கள்; மாற்றம் இருந்தால் சொல்லுங்கள்.",
    },
    "confirm_address": {
        "en": "To confirm your delivery address: {line1}; landmark: {landmark}; {city} - {pincode}. Reply YES to confirm, or send the correction.",
        "hinglish": "Aapka delivery address confirm kar lein: {line1}; landmark: {landmark}; {city} - {pincode}. Sahi hai toh YES likhiye, ya sahi address bhejiye.",
        "hi": "आपका डिलीवरी पता पुष्टि कर लें: {line1}; लैंडमार्क: {landmark}; {city} - {pincode}। सही है तो YES लिखिए, या सही पता भेजिए।",
        "ta": "உங்கள் டெலிவரி முகவரியை உறுதிப்படுத்த: {line1}; அடையாளம்: {landmark}; {city} - {pincode}. சரி என்றால் YES என்று பதிலளியுங்கள்; இல்லையெனில் திருத்தத்தை அனுப்புங்கள்.",
    },
    "confirm_prepaid": {
        "en": "To confirm: switch this order from cash on delivery to online payment ({amount})? Dellivery will send you the payment link. Reply YES to confirm.",
        "hinglish": "Confirm kar lein: is order ko cash on delivery se online payment ({amount}) mein badal dein? Dellivery aapko payment link bhejega. Sahi hai toh YES likhiye.",
        "hi": "पुष्टि कर लें: क्या इस ऑर्डर को कैश ऑन डिलीवरी से ऑनलाइन भुगतान ({amount}) में बदल दें? Dellivery आपको भुगतान लिंक भेजेगा। सही है तो YES लिखिए।",
        "ta": "உறுதிப்படுத்த: இந்த ஆர்டரை கேஷ் ஆன் டெலிவரியிலிருந்து ஆன்லைன் பேமெண்ட்டுக்கு ({amount}) மாற்றலாமா? Dellivery உங்களுக்கு பேமெண்ட் லிங்க் அனுப்பும். சரி என்றால் YES என்று பதிலளியுங்கள்.",
    },
    "confirm_rto": {
        "en": "To confirm: you do not want this order and we should return it to the seller? Reply YES to confirm, or NO if you still want it delivered.",
        "hinglish": "Confirm kar lein: aapko yeh order nahi chahiye aur hum ise seller ko wapas bhej dein? Sahi hai toh YES likhiye; agar delivery chahiye toh NO.",
        "hi": "पुष्टि कर लें: आपको यह ऑर्डर नहीं चाहिए और हम इसे विक्रेता को वापस भेज दें? सही है तो YES लिखिए; अगर डिलीवरी चाहिए तो NO।",
        "ta": "உறுதிப்படுத்த: இந்த ஆர்டர் உங்களுக்கு வேண்டாம், விற்பனையாளருக்குத் திருப்பி அனுப்பலாமா? சரி என்றால் YES என்று பதிலளியுங்கள்; டெலிவரி வேண்டுமென்றால் NO.",
    },
    "ask_address_missing": {
        "en": "Thanks. I still need: {missing}. Please send it.",
        "hinglish": "Dhanyavaad. Mujhe abhi yeh bhi chahiye: {missing}. Kripya bhej dijiye.",
        "hi": "धन्यवाद। मुझे अभी यह भी चाहिए: {missing}। कृपया भेज दीजिए।",
        "ta": "நன்றி. இன்னும் தேவை: {missing}. தயவுசெய்து அனுப்புங்கள்.",
    },
    "ask_address_full": {
        "en": "Please send your full address: house/flat number, street or area, a nearby landmark and your 6-digit pincode.",
        "hinglish": "Kripya poora address bhejiye: ghar/flat number, gali ya area, paas ka landmark aur 6-digit pincode.",
        "hi": "कृपया पूरा पता भेजिए: मकान/फ्लैट नंबर, गली या इलाका, पास का लैंडमार्क और 6 अंकों का पिनकोड।",
        "ta": "முழு முகவரியை அனுப்புங்கள்: வீடு/ஃபிளாட் எண், தெரு அல்லது பகுதி, அருகிலுள்ள அடையாளம் (landmark) மற்றும் 6 இலக்க பின்கோடு.",
    },
    "ask_house_no": {
        "en": "Could you also share the house or flat number? If there is none, reply NONE.",
        "hinglish": "Kya aap ghar ya flat number bhi bata sakte hain? Agar nahi hai toh NONE likhiye.",
        "hi": "क्या आप मकान या फ्लैट नंबर भी बता सकते हैं? अगर नहीं है तो NONE लिखिए।",
        "ta": "வீடு அல்லது ஃபிளாட் எண்ணையும் சொல்ல முடியுமா? இல்லையெனில் NONE என்று பதிலளியுங்கள்.",
    },
    "pincode_invalid": {
        "en": "{pin} is not a valid 6-digit pincode. Please send the correct pincode.",
        "hinglish": "{pin} sahi 6-digit pincode nahi hai. Kripya sahi pincode bhejiye.",
        "hi": "{pin} सही 6 अंकों का पिनकोड नहीं है। कृपया सही पिनकोड भेजिए।",
        "ta": "{pin} சரியான 6 இலக்க பின்கோடு அல்ல. சரியான பின்கோடை அனுப்புங்கள்.",
    },
    "pincode_unserviceable": {
        "en": "Sorry, we do not deliver to pincode {pin}. Please check it, or send another address with its pincode.",
        "hinglish": "Maaf kijiye, pincode {pin} par hamari delivery nahi hoti. Kripya pincode check kijiye, ya doosra address pincode ke saath bhejiye.",
        "hi": "माफ़ कीजिए, पिनकोड {pin} पर हमारी डिलीवरी नहीं होती। कृपया पिनकोड जाँचिए, या दूसरा पता पिनकोड के साथ भेजिए।",
        "ta": "மன்னிக்கவும், பின்கோடு {pin}-க்கு நாங்கள் டெலிவரி செய்வதில்லை. பின்கோடை சரிபார்க்கவும், அல்லது வேறு முகவரியை பின்கோடுடன் அனுப்புங்கள்.",
    },
    "address_rejected": {
        "en": "Our system could not accept that address. Please re-check and send the full address with landmark and pincode.",
        "hinglish": "Hamara system yeh address accept nahi kar paya. Kripya dobara check karke poora address landmark aur pincode ke saath bhejiye.",
        "hi": "हमारा सिस्टम यह पता स्वीकार नहीं कर पाया। कृपया दोबारा जाँचकर पूरा पता लैंडमार्क और पिनकोड के साथ भेजिए।",
        "ta": "எங்கள் சிஸ்டம் அந்த முகவரியை ஏற்கவில்லை. மீண்டும் சரிபார்த்து, முழு முகவரியை அடையாளம் மற்றும் பின்கோடுடன் அனுப்புங்கள்.",
    },
    "reattempt_rejected": {
        "en": "Our system could not book that slot.",
        "hinglish": "Hamara system woh slot book nahi kar paya.",
        "hi": "हमारा सिस्टम वह स्लॉट बुक नहीं कर पाया।",
        "ta": "எங்கள் சிஸ்டம் அந்த நேரத்தை பதிவு செய்ய முடியவில்லை.",
    },
    "done_reattempt": {
        "en": "Done. Your delivery is scheduled for {date}, {slot}. Please keep your phone reachable. Thank you!",
        "hinglish": "Ho gaya. Aapki delivery {date}, {slot} ke liye schedule ho gayi hai. Kripya phone chalu rakhiye. Dhanyavaad!",
        "hi": "हो गया। आपकी डिलीवरी {date}, {slot} के लिए तय हो गई है। कृपया फ़ोन चालू रखिए। धन्यवाद!",
        "ta": "முடிந்தது. உங்கள் டெலிவரி {date}, {slot} நேரத்திற்கு திட்டமிடப்பட்டுள்ளது. உங்கள் போனை தொடர்பில் வைத்திருங்கள். நன்றி!",
    },
    "done_address": {
        "en": "Done. Your address is updated and the courier will use it on the next attempt. If you prefer a particular day and time, tell me. Thank you!",
        "hinglish": "Ho gaya. Aapka address update ho gaya hai aur courier agli baar isi par aayega. Agar koi khaas din aur samay chahiye toh bata dijiye. Dhanyavaad!",
        "hi": "हो गया। आपका पता अपडेट हो गया है और कूरियर अगली बार इसी पर आएगा। अगर कोई खास दिन और समय चाहिए तो बता दीजिए। धन्यवाद!",
        "ta": "முடிந்தது. உங்கள் முகவரி புதுப்பிக்கப்பட்டது; அடுத்த முறை கூரியர் இதையே பயன்படுத்துவார். குறிப்பிட்ட நாள், நேரம் வேண்டுமெனில் சொல்லுங்கள். நன்றி!",
    },
    "done_prepaid": {
        "en": "Done. Your order is switched to online payment. Dellivery will send you the payment link shortly. Thank you!",
        "hinglish": "Ho gaya. Aapka order online payment mein badal diya gaya hai. Dellivery aapko jald hi payment link bhejega. Dhanyavaad!",
        "hi": "हो गया। आपका ऑर्डर ऑनलाइन भुगतान में बदल दिया गया है। Dellivery आपको जल्द ही भुगतान लिंक भेजेगा। धन्यवाद!",
        "ta": "முடிந்தது. உங்கள் ஆர்டர் ஆன்லைன் பேமெண்ட்டுக்கு மாற்றப்பட்டது. Dellivery விரைவில் பேமெண்ட் லிங்க் அனுப்பும். நன்றி!",
    },
    "done_rto": {
        "en": "Understood. We have marked the order to be returned to the seller. Thank you for letting us know.",
        "hinglish": "Samajh gaye. Humne order ko seller ko wapas bhejne ke liye mark kar diya hai. Batane ke liye dhanyavaad.",
        "hi": "समझ गए। हमने ऑर्डर को विक्रेता को वापस भेजने के लिए दर्ज कर दिया है। बताने के लिए धन्यवाद।",
        "ta": "புரிந்தது. ஆர்டரை விற்பனையாளருக்குத் திருப்பி அனுப்ப பதிவு செய்துள்ளோம். தெரிவித்ததற்கு நன்றி.",
    },
    "write_pending": {
        "en": "Thank you, I have noted your request. Our system is slow right now, so our team will confirm it here shortly.",
        "hinglish": "Dhanyavaad, maine aapki request note kar li hai. Hamara system abhi dheema hai, isliye hamari team jald hi yahin confirm karegi.",
        "hi": "धन्यवाद, मैंने आपका अनुरोध नोट कर लिया है। हमारा सिस्टम अभी धीमा है, इसलिए हमारी टीम जल्द ही यहीं पुष्टि करेगी।",
        "ta": "நன்றி, உங்கள் கோரிக்கையை குறித்துக்கொண்டேன். எங்கள் சிஸ்டம் இப்போது மெதுவாக உள்ளது; எங்கள் குழு விரைவில் இங்கே உறுதிப்படுத்தும்.",
    },
    "no_promise": {
        "en": "I am not able to offer discounts, refunds or free delivery on this order. What I can do is deliver it again at a day and time you choose, or return it to the seller. Which would you prefer?",
        "hinglish": "Main is order par discount, refund ya free delivery nahi de sakta. Main aapke bataye din aur samay par dobara delivery kar sakta hoon, ya order seller ko wapas bhej sakta hoon. Aap kya chahenge?",
        "hi": "मैं इस ऑर्डर पर छूट, रिफंड या मुफ़्त डिलीवरी नहीं दे सकता। मैं आपके बताए दिन और समय पर दोबारा डिलीवरी कर सकता हूँ, या ऑर्डर विक्रेता को वापस भेज सकता हूँ। आप क्या चाहेंगे?",
        "ta": "இந்த ஆர்டருக்கு தள்ளுபடி, ரீஃபண்ட் அல்லது இலவச டெலிவரி என்னால் வழங்க முடியாது. நீங்கள் சொல்லும் நாள், நேரத்தில் மீண்டும் டெலிவரி செய்யலாம், அல்லது ஆர்டரை விற்பனையாளருக்குத் திருப்பி அனுப்பலாம். எது வேண்டும்?",
    },
    "redirect": {
        "en": "I can only help with the delivery of your {brand} order.",
        "hinglish": "Main sirf aapke {brand} order ki delivery mein madad kar sakta hoon.",
        "hi": "मैं केवल आपके {brand} ऑर्डर की डिलीवरी में मदद कर सकता हूँ।",
        "ta": "உங்கள் {brand} ஆர்டர் டெலிவரி பற்றி மட்டுமே என்னால் உதவ முடியும்.",
    },
    "clarify": {
        "en": "Sorry, I did not understand that.",
        "hinglish": "Maaf kijiye, main samajh nahi paya.",
        "hi": "माफ़ कीजिए, मैं समझ नहीं पाया।",
        "ta": "மன்னிக்கவும், எனக்குப் புரியவில்லை.",
    },
    "restate_slot": {
        "en": "Which day (today, tomorrow or day after) and time (morning, afternoon or evening) should we deliver?",
        "hinglish": "Kaun se din (aaj, kal ya parso) aur kis samay (subah, dopahar ya shaam) delivery karein?",
        "hi": "किस दिन (आज, कल या परसों) और किस समय (सुबह, दोपहर या शाम) डिलीवरी करें?",
        "ta": "எந்த நாள் (இன்று, நாளை அல்லது நாளை மறுநாள்), எந்த நேரம் (காலை, மதியம் அல்லது மாலை) டெலிவரி செய்யலாம்?",
    },
    "restate_refused": {
        "en": "Do you still want this order? Reply YES to have it delivered again, or NO to return it to the seller.",
        "hinglish": "Kya aapko yeh order chahiye? Dobara delivery ke liye YES likhiye, ya seller ko wapas bhejne ke liye NO.",
        "hi": "क्या आपको यह ऑर्डर चाहिए? दोबारा डिलीवरी के लिए YES लिखिए, या विक्रेता को वापस भेजने के लिए NO।",
        "ta": "இந்த ஆர்டர் உங்களுக்கு வேண்டுமா? மீண்டும் டெலிவரி செய்ய YES; விற்பனையாளருக்குத் திருப்பி அனுப்ப NO என்று பதிலளியுங்கள்.",
    },
    "restate_cod": {
        "en": "Would you like to pay online (reply YES for a payment link), or should we bring it again with cash? If cash, tell me the day and time.",
        "hinglish": "Kya aap online payment karna chahenge (payment link ke liye YES likhiye), ya hum cash ke saath dobara aayein? Cash ke liye din aur samay bataiye.",
        "hi": "क्या आप ऑनलाइन भुगतान करना चाहेंगे (भुगतान लिंक के लिए YES लिखिए), या हम नकद के साथ दोबारा आएँ? नकद के लिए दिन और समय बताइए।",
        "ta": "ஆன்லைனில் பணம் செலுத்த விரும்புகிறீர்களா (பேமெண்ட் லிங்க் பெற YES), அல்லது பணத்துடன் மீண்டும் வரலாமா? பணம் என்றால் நாள், நேரம் சொல்லுங்கள்.",
    },
    "restate_confirm": {
        "en": "Please reply YES to confirm, or tell me what to change.",
        "hinglish": "Confirm karne ke liye YES likhiye, ya badlav bataiye.",
        "hi": "पुष्टि के लिए YES लिखिए, या बदलाव बताइए।",
        "ta": "உறுதிப்படுத்த YES என்று பதிலளியுங்கள்; மாற்றம் இருந்தால் சொல்லுங்கள்.",
    },
    "confirm_no": {
        "en": "No problem. Please tell me what to change.",
        "hinglish": "Koi baat nahi. Kripya bataiye kya badalna hai.",
        "hi": "कोई बात नहीं। कृपया बताइए क्या बदलना है।",
        "ta": "பரவாயில்லை. என்ன மாற்ற வேண்டும் என்று சொல்லுங்கள்.",
    },
    "abuse_close": {
        "en": "I am sorry for the trouble. I will close this chat now. If you need help with this order later, please contact {support}.",
        "hinglish": "Asuvidha ke liye khed hai. Main yeh chat ab band kar raha hoon. Agar is order ke liye baad mein madad chahiye, toh {support} se sampark kijiye.",
        "hi": "असुविधा के लिए खेद है। मैं यह चैट अब बंद कर रहा हूँ। अगर इस ऑर्डर के लिए बाद में मदद चाहिए, तो {support} से संपर्क कीजिए।",
        "ta": "சிரமத்திற்கு வருந்துகிறேன். இந்த உரையாடலை இப்போது முடிக்கிறேன். இந்த ஆர்டர் குறித்து பின்னர் உதவி தேவைப்பட்டால், {support}-ஐ தொடர்பு கொள்ளுங்கள்.",
    },
    "opt_out_confirm": {
        "en": "You have been unsubscribed. You will not receive any more messages from us about deliveries.",
        "hinglish": "Aapko unsubscribe kar diya gaya hai. Ab aapko delivery ke baare mein hamari taraf se koi message nahi aayega.",
        "hi": "आपको अनसब्सक्राइब कर दिया गया है। अब आपको डिलीवरी के बारे में हमारी ओर से कोई संदेश नहीं आएगा।",
        "ta": "உங்கள் சந்தா நீக்கப்பட்டது. டெலிவரி குறித்து இனி எங்களிடமிருந்து எந்த செய்தியும் வராது.",
    },
    "reminder": {
        "en": "Reminder: your {brand} order is waiting for delivery. Please reply here so we can deliver it at a time that suits you.",
        "hinglish": "Reminder: aapka {brand} order delivery ke liye ruka hua hai. Kripya yahan reply kijiye taaki hum aapke samay par delivery kar sakein.",
        "hi": "रिमाइंडर: आपका {brand} ऑर्डर डिलीवरी के लिए रुका हुआ है। कृपया यहाँ जवाब दीजिए ताकि हम आपके समय पर डिलीवरी कर सकें।",
        "ta": "நினைவூட்டல்: உங்கள் {brand} ஆர்டர் டெலிவரிக்காக காத்திருக்கிறது. உங்களுக்கு வசதியான நேரத்தில் டெலிவரி செய்ய இங்கே பதிலளியுங்கள்.",
    },
    "handoff": {
        "en": "I am passing this to our team. Someone from Dellivery will reply here.",
        "hinglish": "Main yeh hamari team ko de raha hoon. Dellivery se koi yahin reply karega.",
        "hi": "मैं यह हमारी टीम को दे रहा हूँ। Dellivery से कोई यहीं जवाब देगा।",
        "ta": "இதை எங்கள் குழுவிடம் ஒப்படைக்கிறேன். Dellivery குழுவினர் இங்கே பதிலளிப்பார்கள்.",
    },
    "already_done": {
        "en": "Your request is already recorded. Thank you!",
        "hinglish": "Aapki request pehle hi record ho chuki hai. Dhanyavaad!",
        "hi": "आपका अनुरोध पहले ही दर्ज हो चुका है। धन्यवाद!",
        "ta": "உங்கள் கோரிக்கை ஏற்கனவே பதிவு செய்யப்பட்டுள்ளது. நன்றி!",
    },
    "already_prepaid": {
        "en": "This order is already set to online payment.",
        "hinglish": "Yeh order pehle se online payment par hai.",
        "hi": "यह ऑर्डर पहले से ऑनलाइन भुगतान पर है।",
        "ta": "இந்த ஆர்டர் ஏற்கனவே ஆன்லைன் பேமெண்ட்டில் உள்ளது.",
    },
}


def lang_of(lang: Optional[str]) -> str:
    return lang if lang in LANGS else "en"


def render(key: str, lang: Optional[str], **values: object) -> str:
    return T[key][lang_of(lang)].format(**values)


def slot_name(slot: str, lang: Optional[str]) -> str:
    return SLOT_NAMES[lang_of(lang)][slot]


def format_date(d: date, lang: Optional[str]) -> str:
    """e.g. 'Friday, 25 Dec' - always with the weekday so a wrong day is easy to spot."""
    lang = lang_of(lang)
    return f"{WEEKDAY_NAMES[lang][d.weekday()]}, {d.day} {MONTH_NAMES[lang][d.month - 1]}"


def format_options(dates: list[date], lang: Optional[str]) -> str:
    return "; ".join(format_date(d, lang) for d in dates)


def missing_fields(fields: list[str], lang: Optional[str]) -> str:
    lang = lang_of(lang)
    names = [FIELD_NAMES[lang][f] for f in fields]
    if len(names) <= 1:
        return "".join(names)
    return ", ".join(names[:-1]) + JOIN_AND[lang] + names[-1]


def greeting(tone: str, lang: Optional[str], name: str) -> str:
    first = (name or "").split()[0] if (name or "").strip() else ""
    text = GREETING.get(tone, GREETING["friendly"])[lang_of(lang)].format(name=first)
    if not first:   # "Hi !" -> "Hi!", "Namaste  ji," -> "Namaste,"
        text = re.sub(r"\s+(?:ji|जी)?\s*([!,])", r"\1", text)
    return text


def money(amount: Optional[float]) -> str:
    if amount is None:
        return "COD"
    return f"₹{int(amount)}" if float(amount).is_integer() else f"₹{amount:.2f}"
