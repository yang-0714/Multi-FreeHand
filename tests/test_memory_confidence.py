import tempfile
import sqlite3
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

from multi_freehand.runtime.memory import DEFAULTS, settings
from multi_freehand.runtime.memory_graph import Graph


class ConfidenceTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        basis = np.eye(8, dtype="float32")
        self.vec = dict(zip("ABCDEFGH", basis))
        self.vec["B2"] = .96*basis[1]+.28*basis[7]
        self.graph = Graph(Path(folder.name), lambda texts: np.stack([self.vec[t] for t in texts]))
        self.addCleanup(self.graph.db.close)

    def weights(self):
        return dict(self.graph.db.execute("SELECT id,weight FROM edges"))

    def test_shared_first_hop_updates_once_and_only_in_direction(self):
        g = self.graph
        g.insert([("A","H","B"),("A","H","B2"),("B","H","C"),("B","H","D"),("E","H","B")])
        paths, ticket = g.suggest([("A","H"),("A","H")], DEFAULTS)
        self.assertEqual(len(paths), 2)
        score = g.feedback(ticket, ["C","B"], DEFAULTS)
        center = self.vec["B"] + self.vec["B2"]
        center /= np.linalg.norm(center)
        y = center @ self.vec["B"]
        self.assertAlmostEqual(score, y)
        weights_before = self.weights()
        self.assertAlmostEqual(g.feedback(ticket, ["B"], {**DEFAULTS, "learning_rate": 0}), y)
        self.assertEqual(self.weights(), weights_before)
        weights = self.weights()
        for i,text in [(1,"B"),(2,"B2")]:
            self.assertAlmostEqual(weights[i], .5+.1*(center @ self.vec[text])*(y-.5))
        self.assertEqual([weights[i] for i in (3,4,5)], [.5]*3)

    def test_confidence_breaks_first_hop_tie_and_outweighs_counts_later(self):
        g = self.graph
        g.insert([("A","H","C"),("A","H","B"),("B","H","D")]+[("B","H","E")]*3)
        with g.db:
            g.db.execute("UPDATE edges SET weight=CASE output WHEN 'B' THEN .85 WHEN 'C' THEN .11 WHEN 'D' THEN .8 ELSE .2 END")
        self.assertEqual(g.query("A","H",{**DEFAULTS,"width":1,"depth":2}), ["B → D"])

    def test_protection_exit_restarts_clock_and_weak_feedback_deletes(self):
        g = self.graph
        cfg = settings({"initial_weight":.9,"learning_rate":.5,"ttl_days":2,"ttl_min_factor":1,"ttl_max_factor":1})
        with patch("time.time",return_value=0):
            g.insert([("A","H","B")],cfg=cfg)
            _, ticket = g.suggest([("A","H")],cfg)
        day=86400
        with patch("time.time",return_value=100*day):
            g.expire(cfg)
            g.feedback(ticket,["C"],cfg)
        self.assertAlmostEqual(self.weights()[1],.45)
        g.expire(cfg,102*day)
        self.assertIn(1,self.weights())
        g.expire(cfg,102*day+1)
        self.assertFalse(self.weights())
        g.insert([("A","H","B")])
        _, ticket=g.suggest([("A","H")],DEFAULTS)
        g.feedback(ticket,["C"],{**DEFAULTS,"learning_rate":1})
        self.assertEqual(g.query("A","H",DEFAULTS),[])

    def test_weighted_result_center_passes_filter_without_moving_output_center(self):
        g = self.graph
        g.insert([("A","H","B"), ("A","G","B2"), ("A","G","C")])
        with g.db:
            g.db.execute("UPDATE edges SET weight=CASE result WHEN 'H' THEN .85 ELSE .15 END")
        paths, ticket = g.suggest([("A","H")], {**DEFAULTS, "min_result_similarity":.95})
        self.assertEqual(len(paths), 1)  # An unweighted edge would score about 0.71 and be filtered.
        g.feedback(ticket, ["B2"], DEFAULTS)
        center = self.vec["B"] + self.vec["B2"]
        center /= np.linalg.norm(center)
        self.assertAlmostEqual(self.weights()[1], .85+.1*(self.vec["B"]@center)*(self.vec["B2"]@center-.85))
        self.assertAlmostEqual(self.weights()[3], .15)

    def test_old_database_migrates_and_protection_survives_reopen(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            db = sqlite3.connect(path/"graph.sqlite3")
            db.execute("""CREATE TABLE edges(id INTEGER PRIMARY KEY AUTOINCREMENT, input TEXT,result TEXT,
                       output TEXT,x BLOB,r BLOB,y BLOB,hit_x REAL,hit_r REAL,hit_y REAL)""")
            db.execute("INSERT INTO edges VALUES (1,'A','H','B',?,?,?,0,0,0)",
                       [self.vec[t].tobytes() for t in "AHB"])
            db.commit()
            db.close()
            g = Graph(path, self.graph.encode)
            self.assertEqual(g.db.execute("SELECT id,weight,hit_x FROM edges").fetchone(), (1,.5,0))
            g.expire({**DEFAULTS,"protect_weight":.5},100*86400)
            g.db.close()
            g = Graph(path, self.graph.encode)
            self.addCleanup(g.db.close)
            g.expire(DEFAULTS,200*86400)
            self.assertEqual(g.db.execute("SELECT protected,hit_x FROM edges").fetchone(), (0,200*86400))
            g.expire(DEFAULTS,230*86400)
            self.assertEqual(g.db.execute("SELECT count(*) FROM edges").fetchone()[0],1)
            g.expire(DEFAULTS,230*86400+1)
            self.assertEqual(g.db.execute("SELECT count(*) FROM edges").fetchone()[0],0)

    def test_low_and_high_samples_have_different_ttl_and_delete_boundary_is_inclusive_for_survival(self):
        g = self.graph
        with patch("time.time",return_value=0):
            for w in (.1,.5,.7,.9):
                g.insert([("A","H","B")],cfg={**DEFAULTS,"initial_weight":w})
        g.expire(DEFAULTS, 7.5*86400)
        self.assertEqual(len(self.weights()),4)
        for days, remaining in [(8,[2,3,4]), (31,[3,4]), (55,[4])]:
            g.expire(DEFAULTS, days*86400)
            self.assertEqual(sorted(self.weights()),remaining)

    def test_feedback_uses_latest_weight_and_never_revives_a_forgotten_row(self):
        g = self.graph
        g.insert([("A","H","B"),("A","H","C")])
        _, t1 = g.suggest([("A","H")],DEFAULTS)
        _, t2 = g.suggest([("A","H")],DEFAULTS)
        g.feedback(t1, ["", None], DEFAULTS)
        self.assertEqual(self.weights(),{1:.5,2:.5})
        g.feedback(t1, ["B"], DEFAULTS)
        g.forget(2)
        g.feedback(t2, ["B"], DEFAULTS)
        self.assertEqual(set(self.weights()),{1})
        self.assertAlmostEqual(self.weights()[1],.595)
