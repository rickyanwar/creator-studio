"""Unit tests for Mode 2 editorial format policy (watch guides and fan polls)."""

import pytest

from app.services.news_article_policy import mode2_article_skip_reason


class TestWatchGuidesPositive:
    @pytest.mark.parametrize(
        "title,content,url",
        [
            (
                "How to watch Kimi Antonelli pick up F1 trophy at FIA Prize Giving Gala",
                "Here are the full details for the ceremony.",
                None,
            ),
            (
                "F1 Qualifying Today: Abu Dhabi Grand Prix 2026 start time, schedule and how to watch live and FREE",
                "Qualifying gets underway at Yas Marina.",
                None,
            ),
            (
                "Guide to Valencia tests: how and where to watch, including TV",
                "Pre-season testing begins Tuesday morning.",
                None,
            ),
            (
                "Horarios Test MotoGP Valencia 850cc y dónde ver a Marc Márquez pilotar por última vez",
                "El circuito Ricardo Tormo acoge la última jornada.",
                None,
            ),
            (
                "Horarios Test MotoGP Valencia y donde ver sin costo",
                "Detalles de la transmisión.",
                None,
            ),
            (
                "Cara menonton MotoGP Valencia 2026 secara gratis",
                "Penggemar di Indonesia dapat menyaksikan sesi tes.",
                None,
            ),
            (
                "Jadwal siaran langsung F1 GP Abu Dhabi 2026 di TV nasional",
                "Balapan dimulai malam hari WIB.",
                None,
            ),
            (
                "Join the official London F1 watch party for the season finale",
                "Doors open two hours before lights out.",
                None,
            ),
            (
                "MotoGP Valencia GP live stream: TV channel and online coverage",
                "TNT Sports and MotoGP VideoPass will air all sessions.",
                None,
            ),
            (
                "What TV channel is Formula 1 on today?",
                "Check your local broadcast listings.",
                None,
            ),
            # French / Italian / German equivalents
            (
                "Comment regarder le Grand Prix d'Abu Dhabi en direct à la TV",
                "Canal+ diffuse la course en direct.",
                None,
            ),
            (
                "Dove vedere la MotoGP di Valencia in diretta TV e streaming",
                "Sky Sport MotoGP trasmette tutte le sessioni.",
                None,
            ),
            (
                "Formel 1 heute: Wo sehen Sie das Qualifying im TV und Stream?",
                "Sky zeigt die Session live.",
                None,
            ),
        ],
    )
    def test_unmistakable_watch_guide_titles(self, title, content, url):
        assert mode2_article_skip_reason(title, content, url) == "watch_guide"

    def test_generic_title_with_watch_guide_body_section(self):
        title = "Abu Dhabi Grand Prix Weekend Preview"
        content = (
            "Lando Norris arrives in Abu Dhabi leading the standings.\n\n"
            "How to watch: Fans in the UK can watch the race live on Sky Sports F1, "
            "while US viewers can stream all sessions on ESPN+.\n\n"
            "Practice begins on Friday."
        )
        assert mode2_article_skip_reason(title, content) == "watch_guide"

    def test_generic_title_with_indonesian_broadcast_clause(self):
        title = "Jelang Seri Penutup MotoGP Valencia"
        content = (
            "Para pembalap bersiap menghadapi sesi terakhir musim ini.\n\n"
            "Untuk cara menonton balapan, penggemar bisa menyaksikannya lewat siaran langsung di Trans7 dan live streaming Vidio."
        )
        assert mode2_article_skip_reason(title, content) == "watch_guide"

    def test_generic_title_with_spanish_watch_clause(self):
        title = "Previa del test de MotoGP en Valencia"
        content = (
            "Varios pilotos estrenan montura en Cheste.\n\n"
            "Dónde ver el test: La retransmisión en directo estará disponible en DAZN España."
        )
        assert mode2_article_skip_reason(title, content) == "watch_guide"

    def test_cross_link_sentence_stripped_but_nearby_substantive_guide_kept(self):
        title = "Valencia GP weekend guide"
        content = (
            "To read the complete breakdown of the times and how to watch in select locations click here. "
            "Fans in the UK can watch the race live on Sky Sports F1 and stream online via NOW TV."
        )
        assert mode2_article_skip_reason(title, content) == "watch_guide"

    def test_headline_tv_channel_and_substantive_body_tune_in_preserved_as_watch_guide(self):
        assert (
            mode2_article_skip_reason(
                "F1 Race Today: 2026 Abu Dhabi Grand Prix start time and TV channel",
                "Action begins at Yas Marina.",
            )
            == "watch_guide"
        )
        assert (
            mode2_article_skip_reason(
                "Abu Dhabi Grand Prix Sunday build-up",
                "UK viewers can tune in on Sky Sports F1 at 12:30 GMT for live coverage.",
            )
            == "watch_guide"
        )

    def test_url_last_slug_reinforces_watch_guide(self):
        title = "Abu Dhabi Grand Prix 2026"
        content = "Everything you need ahead of Sunday's finale."
        url = "https://www.autosport.com/f1/news/how-to-watch-abu-dhabi-gp-live-stream.html"
        assert mode2_article_skip_reason(title, content, url) == "watch_guide"

    def test_url_last_slug_percent_encoded_accents(self):
        title = "Previa GP de Valencia"
        content = "Todo listo para el cierre de temporada."
        url = "https://es.motorsport.com/motogp/news/horarios-y-d%C3%B3nde-ver-test-valencia/"
        assert mode2_article_skip_reason(title, content, url) == "watch_guide"


class TestWatchGuidesNegative:
    @pytest.mark.parametrize(
        "title,content,url",
        [
            (
                "Watch Hamilton's incredible pass on the final lap at Silverstone",
                "The seven-time champion pulled off a bold move into Stowe.",
                None,
            ),
            (
                "Watch: Verstappen saves huge slide during Q3",
                "Red Bull's driver kept it out of the barrier.",
                None,
            ),
            (
                "Abu Dhabi Grand Prix 2026: Official weekend schedule and session times",
                "FP1 starts at 10:30 local time, followed by FP2 at 14:00.",
                None,
            ),
            (
                "Horarios del Gran Premio de Valencia 2026 de MotoGP",
                "La carrera principal será el domingo a las 14:00 hora local.",
                None,
            ),
            (
                "Jadwal MotoGP Mandalika 2026: Dari sesi latihan hingga balapan",
                "Sesi kualifikasi digelar pada Sabtu pagi.",
                None,
            ),
            (
                "Abu Dhabi GP Qualifying Results: Norris beats Piastri to pole",
                "McLaren locked out the front row in dramatic fashion.",
                None,
            ),
            (
                "Live updates: F1 Abu Dhabi Grand Prix race report",
                "Follow our live text coverage as the 58-lap race unfolds.",
                None,
            ),
            (
                "Formula 1 agrees new multi-year US TV rights deal with Apple",
                "The broadcast rights partnership begins next season and covers live coverage.",
                None,
            ),
            (
                "MotoGP announces new television rights extension in Spain",
                "Dorna confirmed the new media rights deal for the next five years.",
                None,
            ),
            (
                "ESPN extends Formula 1 TV coverage deal through 2029",
                "The broadcaster signed a new TV coverage contract for the US market.",
                None,
            ),
            (
                "F1 TV Pro suffers live stream outage during qualifying",
                "Subscribers reported buffering issues during Q2.",
                None,
            ),
            (
                "Verstappen prefers to watch MotoGP on TV during off-weekends",
                "The Dutchman said he enjoys following two-wheel racing from home.",
                None,
            ),
        ],
    )
    def test_non_guide_articles_preserved(self, title, content, url):
        assert mode2_article_skip_reason(title, content, url) is None

    def test_ignores_watch_guide_in_query_or_fragment(self):
        title = "Verstappen takes pole position in Abu Dhabi"
        content = "A dominant lap secured first place on the grid."
        url = "https://www.autosport.com/f1/news/verstappen-pole?redirect=how-to-watch#live-stream"
        assert mode2_article_skip_reason(title, content, url) is None

    def test_past_broadcast_ratings_news_preserved(self):
        title = "Las Vegas GP sets new US viewership record"
        content = "The race was broadcast live on ESPN and drew 1.8 million viewers."
        assert mode2_article_skip_reason(title, content) is None

    def test_race_result_with_trailing_how_to_watch_cross_link_sentence_preserved(self):
        title = "Abu Dhabi GP Race Results: Norris wins tense season finale"
        content = (
            "Lando Norris controlled the closing stint to take victory by four seconds.\n\n"
            "To read the complete breakdown of the times and how to watch in select locations click here."
        )
        assert mode2_article_skip_reason(title, content) is None

    def test_broadcast_rights_news_with_rights_to_broadcast_body_preserved(self):
        title = "Formula 1 confirms new UK broadcast rights agreement"
        content = (
            "Sky Sports have exclusive rights to broadcast F1 through the 2029 season, "
            "so all of the dates below will be shown live on Sky Sports F1."
        )
        assert mode2_article_skip_reason(title, content) is None

    def test_broadcast_rights_headline_with_separate_live_channel_paragraph_preserved(self):
        title = "Sky Sports extends exclusive F1 broadcast rights deal until 2029"
        content = (
            "The multi-year extension keeps every grand prix weekend on the network.\n\n"
            "All 24 race weekends will be shown live on Sky Sports F1 across the season."
        )
        assert mode2_article_skip_reason(title, content) is None

    def test_body_bare_tv_channel_or_tv_coverage_mention_about_pundit_preserved(self):
        title = "Brundle questions Ferrari pit strategy after Abu Dhabi qualifying"
        content = (
            "Former driver Martin Brundle criticized the tyre call during Sky Sports' TV coverage, "
            "while another pundit on the TV channel backed Leclerc's approach."
        )
        assert mode2_article_skip_reason(title, content) is None


class TestFanPollsPositive:
    @pytest.mark.parametrize(
        "title,content,url",
        [
            (
                "F1 fan poll: Should Red Bull promote Hadjar for 2027?",
                "Let us know your pick below.",
                None,
            ),
            (
                "POLL: Who was your standout rookie of the 2026 season?",
                "Have your say in our readers' poll below.",
                None,
            ),
            (
                "Readers' poll results: 72% believe McLaren will defend the title",
                "Over 4,000 fans voted in our post-season survey.",
                None,
            ),
            (
                "Encuesta: ¿Quién ganará el Mundial de MotoGP 2026?",
                "Vota en nuestra encuesta y deja tu opinión.",
                None,
            ),
            (
                "Hasil polling pembaca: Mayoritas pilih Bagnaia juara",
                "Sebanyak 64% pembaca memilih pembalap Ducati tersebut.",
                None,
            ),
            (
                "Polling: Siapa pembalap terbaik MotoGP 2026?",
                "Berikan suara Anda di bawah ini.",
                None,
            ),
            (
                "Sondage : Verstappen est-il le favori pour 2026 ?",
                "Votez maintenant dans notre sondage ci-dessous.",
                None,
            ),
            (
                "Sondaggio: Ferrari ha fatto la scelta giusta?",
                "Vota nel nostro sondaggio qui sotto.",
                None,
            ),
            (
                "Umfrage: Wer gewinnt den Saisonauftakt in Australien?",
                "Stimmt jetzt in unserer Umfrage ab.",
                None,
            ),
        ],
    )
    def test_publisher_polls_rejected(self, title, content, url):
        assert mode2_article_skip_reason(title, content, url) == "fan_poll"

    def test_generic_title_with_voting_instructions_in_body(self):
        title = "Ferrari's bold strategy call sparks debate"
        content = (
            "Charles Leclerc finished fourth after a late pit stop.\n\n"
            "Have your say and cast your vote in our poll below on whether Ferrari got it right."
        )
        assert mode2_article_skip_reason(title, content) == "fan_poll"

    def test_generic_title_with_poll_tally_in_body(self):
        title = "Fans react to sprint format proposal"
        content = (
            "Formula 1 has floated a revised weekend schedule.\n\n"
            "According to our poll, 68% of readers voted against adding more sprint races, "
            "while 32% of respondents backed the plan."
        )
        assert mode2_article_skip_reason(title, content) == "fan_poll"

    def test_third_party_own_driver_of_the_day_poll_rejected(self):
        title = "Vote in our Driver of the Day poll after the Abu Dhabi GP"
        content = "Pick your top performer in our Crash.net poll below."
        url = "https://www.crash.net/f1/news/our-driver-of-the-day-poll"
        assert mode2_article_skip_reason(title, content, url) == "fan_poll"

    def test_third_party_borrow_rider_of_the_race_rejected(self):
        title = "Autosport readers' Rider of the Race poll: Who stood out in Valencia?"
        content = "Cast your vote in our poll below."
        url = "https://www.autosport.com/motogp/news/readers-rider-of-the-race-poll"
        assert mode2_article_skip_reason(title, content, url) == "fan_poll"

    def test_lookalike_official_domain_rejected(self):
        title = "Fan poll: Who will win the championship?"
        content = "Vote in our poll below."
        url = "https://www.formula1.com.fan-site.example/fan-poll"
        assert mode2_article_skip_reason(title, content, url) == "fan_poll"

    def test_lookalike_prefix_domain_rejected(self):
        title = "Fan poll: Best MotoGP overtake?"
        content = "Vote in our poll below."
        url = "https://fake-motogp.com/fan-poll"
        assert mode2_article_skip_reason(title, content, url) == "fan_poll"

    def test_ancillary_official_source_link_does_not_save_third_party_poll(self):
        title = "Vote in our F1 fan poll: Best race of 2026"
        content = (
            "Cast your vote in our poll below. [Source: https://www.formula1.com/en/results]\n\n"
            "Source: https://www.formula1.com/en/results/2026\n"
            "Via https://www.motogp.com/en/news\n"
            "https://www.formula1.com/en/latest\n"
            "Read more: https://www.motogp.com/en/news"
        )
        url = "https://www.gpfans.com/en/f1-news/fan-poll-best-race"
        assert mode2_article_skip_reason(title, content, url) == "fan_poll"

    def test_tech_roundup_weekly_survey_not_flagged_as_poll(self):
        title = "F1 tech analysis: Our weekly survey of floor upgrades"
        content = "Teams brought revised sidepods and beam wings to Abu Dhabi."
        assert mode2_article_skip_reason(title, content) is None

    def test_unrelated_official_domain_in_body_does_not_whitelist_generic_poll(self):
        title = "F1 fan poll: Who has the strongest 2026 driver line-up?"
        content = (
            "According to the official entry list published on formula1.com, eleven teams are set to race.\n\n"
            "Cast your vote in the poll below and see the live results."
        )
        url = "https://www.planetf1.com/news/best-lineup-fan-poll"
        assert mode2_article_skip_reason(title, content, url) == "fan_poll"

    def test_unrelated_motogp_domain_in_body_does_not_whitelist_publisher_poll(self):
        title = "MotoGP poll: Will Ducati dominate again in 2026?"
        content = (
            "Full championship standings are archived on motogp.com after Valencia.\n\n"
            "Vote in the poll below to share your prediction."
        )
        url = "https://www.crash.net/motogp/news/ducati-dominance-poll"
        assert mode2_article_skip_reason(title, content, url) == "fan_poll"

    def test_body_voting_below_in_latest_poll_by_named_publisher(self):
        title = "Verstappen questions Red Bull balance after Abu Dhabi practice"
        content = (
            "Max Verstappen finished fourth in second practice at Yas Marina.\n\n"
            "Let us know what you think by voting below in the latest poll by RacingNews365!"
        )
        assert mode2_article_skip_reason(title, content) == "fan_poll"

    def test_body_fans_who_voted_in_subsequent_poll_by_named_publisher(self):
        title = "Norris and Piastri clash sparks debate over McLaren team orders"
        content = (
            "McLaren declined to swap positions on the final lap.\n\n"
            "A majority of F1 fans who voted in a subsequent poll by RacingNews365 agree."
        )
        assert mode2_article_skip_reason(title, content) == "fan_poll"

    def test_named_publisher_poll_borrowing_official_award_name_rejected(self):
        title = "Abu Dhabi GP Driver of the Day debate"
        content = "Let us know what you think by voting below in the latest poll by RacingNews365!"
        assert mode2_article_skip_reason(title, content) == "fan_poll"

    def test_body_poll_tally_using_per_cent_and_percent_rejected(self):
        assert (
            mode2_article_skip_reason(
                "Red Bull comfortably backed to hand McLaren final day F1 defeat",
                (
                    "Red Bull has been installed as the clear favourite among readers, "
                    "with the poll closing at 58.5 per cent to 41.5 in Red Bull's favour."
                ),
            )
            == "fan_poll"
        )
        assert (
            mode2_article_skip_reason(
                "Norris penalty sparks debate across the paddock",
                "Asked whether the sanction was fair, 60.6 percent of respondents backed the stewards.",
            )
            == "fan_poll"
        )



class TestFanPollsNegativeAndOfficialExceptions:
    @pytest.mark.parametrize(
        "title,content,url",
        [
            (
                "FIA voted to approve 2026 power unit rules tweak",
                "The World Motor Sport Council voted unanimously to ratify the update.",
                None,
            ),
            (
                "F1 Commission to vote on sprint qualifying format",
                "Team principals will vote on the proposal next week.",
                None,
            ),
            (
                "GPDA drivers voted against strict swearing penalties",
                "All 20 drivers backed the joint statement.",
                None,
            ),
            (
                "Norris takes pole position in Abu Dhabi",
                "He brushed off an online poll predicting a Red Bull sweep.",
                None,
            ),
            # Named official F1 & MotoGP awards reported by third-party publishers
            (
                "Kimi Antonelli wins Formula 1 Driver of the Day in Abu Dhabi",
                "The Mercedes rookie claimed 31% of the official fan vote.",
                "https://www.autosport.com/f1/news/antonelli-wins-driver-of-the-day",
            ),
            (
                "F1 Driver of the Day: Leclerc takes honours after Austin charge",
                "Fans voted the Ferrari driver top after his recovery from P12.",
                "https://www.motorsport.com/f1/news/leclerc-driver-of-the-day",
            ),
            (
                "Get ready to vote: MotoGP Rider of the Race is back for 2026",
                "Fans can choose their Rider of the Race after every Grand Prix.",
                "https://www.crash.net/motogp/news/rider-of-the-race-returns",
            ),
            (
                "Marc Marquez claims MotoGP Rider of the Race at Valencia",
                "The Ducati rider topped the fan vote following his victory.",
                "https://www.speedweek.com/motogp/news/marquez-rider-of-the-race",
            ),
            # Official domains (including subdomains)
            (
                "Cast your vote for F1's Best Livery of 2026",
                "Vote now in the fan poll on our website.",
                "https://www.formula1.com/en/latest/article/best-livery-vote",
            ),
            (
                "Fan poll: Vote for your favourite MotoGP moment of the season",
                "Have your say and cast your vote below.",
                "https://vote.motogp.com/en/best-moment-poll",
            ),
            # Explicit official organizer attribution on third-party site
            (
                "Formula 1 opens official fan vote for 2026 Overtake of the Year",
                "Fans can vote on formula1.com until Friday.",
                "https://www.planetf1.com/news/f1-overtake-of-the-year-vote",
            ),
            (
                "MotoGP launches official MotoGP fan vote for Best Race of 2026",
                "Supporters can submit their choice via motogp.com or the official MotoGP app.",
                "https://www.motorsport.com/motogp/news/official-motogp-fan-vote",
            ),
        ],
    )
    def test_governance_and_official_series_votes_preserved(self, title, content, url):
        assert mode2_article_skip_reason(title, content, url) is None

    def test_ordinary_comments_prompt_preserved(self):
        title = "Verstappen reflects on Red Bull pace in Abu Dhabi"
        content = (
            "The reigning champion expects a close qualifying battle on Saturday.\n\n"
            "Let us know what you think in the comments."
        )
        assert mode2_article_skip_reason(title, content) is None

    def test_general_reference_to_f1_voters_preserved(self):
        title = "Sprint format remains a talking point ahead of 2027"
        content = "A majority of F1 voters have long debated whether sprint races improve Sunday action."
        assert mode2_article_skip_reason(title, content) is None

    def test_official_driver_and_rider_awards_with_poll_by_margin_or_series_preserved(self):
        assert (
            mode2_article_skip_reason(
                "Kimi Antonelli wins Formula 1 Driver of the Day in Abu Dhabi",
                "Antonelli won the official Driver of the Day poll by a clear margin.",
            )
            is None
        )
        assert (
            mode2_article_skip_reason(
                "Marc Marquez claims MotoGP Rider of the Race in Valencia",
                "He topped the official Rider of the Race poll by MotoGP on motogp.com.",
            )
            is None
        )

    def test_normal_sporting_percentages_with_per_cent_and_percent_preserved(self):
        title = "Verstappen targets dominant win rate in Abu Dhabi finale"
        content = (
            "Verstappen holds a 60 per cent win rate at Yas Marina and Ferrari improved straight-line efficiency "
            "by 15 percent over last year, brushing off an online poll predicting a McLaren sweep."
        )
        assert mode2_article_skip_reason(title, content) is None



class TestNoiseFilteringAndPrecedence:
    def test_excludes_read_more_related_and_baca_juga_teasers(self):
        title = "Verstappen reflects on 2026 championship battle"
        content = (
            "The Red Bull driver praised his mechanics after a gruelling season.\n\n"
            "Read more: How to watch the FIA Prize Giving Gala live and FREE\n"
            "Related: Vote in our fan poll on the best driver of 2026\n"
            "Baca juga: Jadwal siaran langsung MotoGP Valencia 2026\n"
            "Lee también: Dónde ver el test de MotoGP en Valencia"
        )
        assert mode2_article_skip_reason(title, content) is None

    def test_excludes_standalone_footer_giveaway(self):
        title = "Ducati unveils special Valencia test livery"
        content = (
            "The Italian manufacturer showed off a white-and-red colour scheme.\n\n"
            "Enter our giveaway below for a chance to win VIP passes and watch the race live! "
            "Vote for your favourite helmet to enter our prize draw."
        )
        assert mode2_article_skip_reason(title, content) is None

    def test_excludes_quoted_news(self):
        title = "Bagnaia laughs off media speculation in Valencia"
        content = (
            '"Fans always ask how to watch our private tests on TV, or tell me to vote in their online polls," '
            "Bagnaia told reporters.\n\n"
            '“You should watch the replay live on TV before judging,” he added.\n\n'
            "> Poll: Should MotoGP change test rules?"
        )
        assert mode2_article_skip_reason(title, content) is None

    def test_excludes_unrelated_video_links(self):
        title = "Top 5 overtakes from the 2026 Formula 1 season"
        content = (
            "This year delivered wheel-to-wheel action across 24 rounds.\n\n"
            "Watch video: Hamilton's double overtake at Turn 1\n"
            "Watch on YouTube: https://www.youtube.com/watch?v=dQw4w9WgXcQ"
        )
        assert mode2_article_skip_reason(title, content) is None

    def test_watch_guide_takes_precedence_over_official_vote(self):
        title = "How to watch the Abu Dhabi GP and vote for F1 Driver of the Day"
        content = "Watch live on Sky Sports F1 and vote on formula1.com during the race."
        url = "https://www.formula1.com/en/latest/how-to-watch-and-vote"
        assert mode2_article_skip_reason(title, content, url) == "watch_guide"

    def test_watch_guide_precedence_with_motogp_rider_of_the_race(self):
        title = "Guide to Valencia GP: Where to watch on TV and Rider of the Race voting"
        content = "Tune in on TNT Sports and cast your MotoGP Rider of the Race vote."
        assert mode2_article_skip_reason(title, content) == "watch_guide"

    @pytest.mark.parametrize(
        "bad_url",
        [
            None,
            "",
            "   ",
            "not-a-url",
            "http://[::1",
            "https://example.com:badport/news/verstappen-wins",
            "://missing-scheme",
        ],
    )
    def test_malformed_or_empty_urls_do_not_crash(self, bad_url):
        assert mode2_article_skip_reason("Verstappen wins in Abu Dhabi", "Clean race from pole.", bad_url) is None
        assert mode2_article_skip_reason("How to watch Abu Dhabi GP live", "TV guide.", bad_url) == "watch_guide"
