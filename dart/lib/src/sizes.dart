/// 大きさと件数の目安。結果には影響しない。変えられるのは、試験で境目を多く踏むため。
library;

// 塊と索引（docs/FORMAT.md）
int blockRows = 1000; // 1つの塊に入れる要素の数の上限
int blockBytes = 1 << 20; // 1つの塊の大きさの目安。大きな要素では件数より先に区切る
int indexRows = 1024; // 索引の1つの塊に入れる項目の数
int maxShapes = 32; // 項目の並び方の種類がこれを超えたら、行のまま保存する
int smallRows = 32; // これより少ない要素は、列に分けず行のまま保存する
int keyPrefix = 64; // 索引の見出しに持つ文字列の長さ（コードポイント）

// 書き込み
int unsyncedMilliseconds = 1000; // sync が false でも、これより長くは書き切りを先延ばしにしない
int partBytes = 32 << 20; // 1回の確定がこれより大きければ、分けて書く
int bigRow = 4096; // これより大きな要素は、変わった所だけをログに書く
int editRatio = 4; // ただし、変わった所が、要素の大きさの 1/4 を超えたら、全体を書く

// 整理
int compactRows = 10000; // ログの中の要素は塊より走査が遅いので、小さくても数が多ければ整理する
int maxPatches = 8; // 1つの塊に重ねるパッチの数
int maxRuns = 6; // 索引の run の数
int sortRows = 100000; // 索引を作るときに、一度にメモリで並べ替える項目の数
int indexInMemory = 20000; // これより大きなコレクションの索引は、整理のときに作る

// 検索
int batchRows = 5000; // 一度に中身を読む要素の数
int scanPerLookup = 20; // 索引を1回引く間に、走査で調べられる要素の数の目安
int manyTouches = 64; // 1つの操作がこれより多くの要素を書いたら、ログの目次には範囲だけを持つ
int replayCost = 5; // 履歴の要素を1つ目次で探す手間が、確定を適用し直す手間の何倍か
