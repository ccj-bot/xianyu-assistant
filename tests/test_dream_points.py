import unittest
from dream_points import select_gift

def item(goods,price,**kw):return {'id':'known','goodsId':goods,'price':price,'paymentMode':'points','enabled':True,'rewards':[{'type':1,'value':100}],'limitCount':0,**kw}
class PointsTests(unittest.TestCase):
 def test_missing_gold_chooses_gold_package_over_stones(self):
  choice=select_gift([item(911007,18),item(911010,18)],'金币不足',807,230,576)
  self.assertEqual(choice['goodsId'],911010)
 def test_resource_package_uses_existing_points_and_preserves_legacy_reserve(self):
  self.assertEqual(select_gift([item(911007,18)],'精铁不足',807,230,576)['price'],18)
  self.assertIsNone(select_gift([item(911007,18)],'精铁不足',590,230,576))
  self.assertIsNone(select_gift([item(911007,18)],'精铁不足',807,10,576))
 def test_unavailable_changed_price_and_external_payment_are_skipped(self):
  for gift in (item(911007,19),item(911007,18,soldOut=True),item(911007,18,paymentMode='cash'),item(911007,18,limitCount=3,leftBuyNum=0)):
   self.assertIsNone(select_gift([gift],'精铁不足',807,230,576))
if __name__=='__main__':unittest.main()
