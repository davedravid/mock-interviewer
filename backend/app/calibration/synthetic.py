"""Answers written on purpose at different quality levels, to fill the calibration set.

Your real answers were mostly strong, so these cover the weak and middle
range. They use made-up work (no facts from your resume) and answer real
bank questions. "level" is what each one is aimed at; it stays here and in
the hidden key, and judges never see it.

Turns are (speaker, text): "candidate" or "interviewer".
"""

SYNTHETIC = [
    {"question_id": "bh-01", "level": "vague", "turns": [
        ("candidate", "Yeah, so there was a time we did not have much data on a feature. We kind of went with our gut "
                      "and talked to a few people, and in the end it worked out okay. I think the main thing is to "
                      "stay flexible and keep learning from users. Data matters but sometimes you just have to move."),
        ("interviewer", "What was the decision, exactly?"),
        ("candidate", "It was about adding a new setting in the app. We added it and people seemed to like it, so it "
                      "was fine."),
    ]},
    {"question_id": "ps-05", "level": "vague", "turns": [
        ("candidate", "I would build an app that helps people stay healthy while working from home. It would have "
                      "reminders, maybe some tips, and a nice dashboard. It should be simple and easy to use so "
                      "people actually use it. Probably also some kind of gamification to keep people engaged. And "
                      "it would work on phone and laptop."),
    ]},
    {"question_id": "bh-07", "level": "all_we", "turns": [
        ("candidate", "We had a big client launch coming up in three weeks and the team was behind. We sat together "
                      "and cut the scope down to what the client really needed. We set up daily check-ins and we "
                      "added an extra round of testing on the payment flow because that was the risky part. We "
                      "shipped on time, and we had only two minor bugs in the first week."),
        ("interviewer", "What was your own part in that?"),
        ("candidate", "We all worked on it together really. We were a small team, so everyone did a bit of "
                      "everything and we made the calls as a group."),
    ]},
    {"question_id": "bh-14", "level": "all_we", "turns": [
        ("candidate", "Our support team kept getting tickets about failed invoice emails, and it was not really "
                      "anyone's job to fix it. We looked into it and found the emails were going to spam for some "
                      "email providers. We worked with the platform team to fix the sender settings and we wrote a "
                      "short help article. After that the tickets about it dropped from around forty a week to "
                      "about five."),
    ]},
    {"question_id": "bh-12", "level": "no_numbers", "turns": [
        ("candidate", "Our sales lead wanted a bulk discount feature because one big customer kept asking for it. I "
                      "thought it would not help most customers, so I pulled the order history and looked at how "
                      "people actually bought. Most customers bought small amounts often, not large orders. I "
                      "showed this to the sales lead in a short meeting, with the chart and a couple of customer "
                      "quotes. He agreed to drop the bulk discount and we built faster reordering instead, which "
                      "customers liked a lot more."),
        ("interviewer", "How did you know customers liked it more?"),
        ("candidate", "People used it a lot after launch and the feedback from the sales team was really good. "
                      "Customers told them it saved time."),
    ]},
    {"question_id": "ma-05", "level": "no_numbers", "turns": [
        ("candidate", "The main metric I would use is how many saved articles actually get read later, because "
                      "saving is easy but reading is the real value. Alongside that I would track how many users "
                      "save at least one article, and whether people who save come back to the app more often. I "
                      "would also watch for a bad sign, like saved lists that just grow and never get opened, "
                      "because that means the feature is a graveyard. I would compare users who use the feature "
                      "with similar users who do not."),
    ]},
    {"question_id": "bh-10", "level": "strong", "turns": [
        ("candidate", "At a B2B invoicing startup I needed the finance team to change how they approved refunds, but "
                      "they did not report to me. Refunds took nine days on average and customers were churning "
                      "over it. I first sat with two people from finance for an afternoon to see why approvals were "
                      "slow, and found most refunds under 200 dollars went through the same three-step check as big "
                      "ones. I proposed a two-week trial where refunds under 200 dollars needed one approval, with a "
                      "weekly audit of a sample so finance kept control. I chose a trial over a policy change "
                      "because it let finance say yes without giving anything up for good. Average refund time "
                      "dropped to two days, the audit found no errors, and finance made it the default."),
    ]},
    {"question_id": "ma-01", "level": "strong", "turns": [
        ("candidate", "First I would check the drop is real: did the tracking or the definition of active change, or "
                      "was there an outage or a holiday? Next I would split the 8% by platform, app version, country "
                      "and new versus returning users, to see if it sits in one place. If it is one app version, I "
                      "would look at what shipped, like a login bug or a broken notification. If it is spread "
                      "evenly, I would look outside, like a competitor launch or a change in app store ranking. I "
                      "would also check the steps before being active, like notifications sent and opened, because "
                      "a drop there often explains a drop in use. Then I would pick the most likely cause, confirm "
                      "it with one clear chart, and agree a fix and a date to check the number again."),
    ]},
    {"question_id": "ps-02", "level": "wandering", "turns": [
        ("candidate", "So voting is really important and a lot of people do not vote, especially young people, and "
                      "I think a big reason is that it feels complicated. When I first voted I did not even know "
                      "where my booth was and I had to ask my neighbour. There are also a lot of fake messages going "
                      "around during elections, which is a huge problem in general with social media, and honestly "
                      "the platforms should do more about it. Anyway, I would build an app. It could show the booth "
                      "on a map, and maybe the candidates too, and their promises, and maybe a chatbot that answers "
                      "questions. It could also remind you on the day. Another idea is to partner with colleges "
                      "because a lot of first-time voters are students, and you could do events. Also it should be "
                      "in many languages. I think the key is making it fun and also trustworthy, and also making "
                      "sure it works on cheap phones because not everyone has a good phone. There are many things "
                      "you could add later too, like live queue times at the booth."),
    ]},
    {"question_id": "bh-08", "level": "middling", "turns": [
        ("candidate", "My manager told me my product specs were too long and engineers were skipping parts of them. "
                      "At first I was a bit defensive, but I asked two engineers and they said the same. I changed "
                      "my specs to start with a one-page summary of the problem, what we are building and what we "
                      "are not building, with details after. Engineers started asking fewer repeat questions in "
                      "planning, and I now ask for feedback on every spec in the first review."),
    ]},
    {"question_id": "ma-07", "level": "middling", "turns": [
        ("candidate", "Not always. Longer sessions could mean people enjoy the product more, but it could also mean "
                      "they are stuck, like a search that does not find things so they keep looking. I would check "
                      "what people are doing in the extra time and whether things like completed tasks or return "
                      "visits went up too. If those went up, it is probably good news."),
        ("interviewer", "How would you tell the two apart in the data?"),
        ("candidate", "I would look at the actions inside the session. If searches and back clicks went up a lot, "
                      "people are probably struggling. If purchases or saves went up, they are getting value."),
    ]},
]
