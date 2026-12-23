"""The real-market ML model on the server: gradient-boosted trees saved as plain arrays
(models/qx20.npz, made by F:\\AI\\temp\\indicator\\models\\train_qx20.py). Needs only numpy, and gives the
same probabilities as the scikit-learn model it was exported from (checked when it is trained)."""
from pathlib import Path

import numpy as np

DEFAULT = Path(__file__).parent / "models" / "qx20.npz"


class Model:
    def __init__(self, path=DEFAULT):
        z = np.load(path)
        self.value, self.feature, self.threshold = z["value"], z["feature"], z["threshold"]
        self.left, self.right, self.leaf = z["left"], z["right"], z["leaf"]
        self.missing_left, self.is_cat, self.bitset_idx = z["missing_left"], z["is_cat"], z["bitset_idx"]
        self.bitsets, self.tree_start, self.bitset_start = z["bitsets"], z["tree_start"], z["bitset_start"]
        self.baseline = float(z["baseline"][0])
        self.feats = [str(f) for f in z["feats"]]
        self.order = z["order"] if "order" in z.files else np.arange(len(self.feats))   # the trees' column order

    def p_up(self, X):
        """Probability that the next candle closes higher, for each row of X (columns = self.feats)."""
        X = np.asarray(X, dtype=np.float64)[:, self.order]
        rows = np.arange(len(X))
        raw = np.full(len(X), self.baseline)
        for start, bstart in zip(self.tree_start, self.bitset_start):
            node = np.full(len(X), start)
            while True:
                live = ~self.leaf[node]
                if not live.any():
                    break
                n = node[live]
                x = X[rows[live], self.feature[n]]
                go_left = np.where(np.isnan(x), self.missing_left[n], x <= self.threshold[n])
                cat = self.is_cat[n] & ~np.isnan(x)
                if cat.any():
                    v = np.clip(np.nan_to_num(x[cat]), 0, 255).astype(np.int64)
                    words = self.bitsets[bstart + self.bitset_idx[n[cat]], v // 32]
                    go_left[cat] = (words >> (v % 32)) & 1 == 1
                node[live] = start + np.where(go_left, self.left[n], self.right[n])
            raw += self.value[node]
        return 1.0 / (1.0 + np.exp(-raw))
