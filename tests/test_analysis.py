import os, tempfile, unittest
os.environ["DB_PATH"]=os.path.join(tempfile.gettempdir(),"apex-winline-test.sqlite3")
os.environ["DISABLE_BACKGROUND"]="1"
import app
class EVTests(unittest.TestCase):
 def test_positive_value_uses_independent_probability(self):
  p={"model_source":"test-model","model_version":"1","events":[{"event_id":"x","home":"A","away":"B","markets":[{"market":"1X2","outcomes":[{"selection":"A","odds":2.1,"model_probability":0.52,"model_source":"test-model"},{"selection":"X","odds":3.4,"model_probability":0.25,"model_source":"test-model"},{"selection":"B","odds":3.6,"model_probability":0.23,"model_source":"test-model"}]}]}]}
  found=app.analyse(p);self.assertTrue(found);self.assertAlmostEqual(found[0]["ev"],0.092,places=3);self.assertGreater(found[0]["edge"],0)
 def test_missing_model_source_is_not_a_signal(self):
  p={"events":[{"event_id":"x","markets":[{"market":"1X2","outcomes":[{"selection":"A","odds":2.5,"model_probability":0.6}]}]}]}
  self.assertEqual(app.analyse(p),[])
if __name__=="__main__":unittest.main()
