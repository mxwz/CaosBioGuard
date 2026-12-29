---
tasks:
- face-liveness
widgets:
  - task: face-detection
    inputs:
      - type: image
    examples:
      - name: 1
        inputs:
          - data: https://modelscope.oss-cn-beijing.aliyuncs.com/test/images/retina_face_detection.jpg
    inferencespec:
      cpu: 4
      gpu: 1
      gpu_memory: 16000
      memory: 43000
domain:
- cv
frameworks:
- pytorch
backbone:
- Resnet
metrics:
- AP
license: MIT License
datasets:
  evaluation:
  - shaoxuan/WIDER_FACE
---

[**简体中文**](README.md) | [**English**](README_en.md)

# FLRGB model card

For a stable API with better performance, see the Vision Open Platform: [face liveness detection](https://vision.aliyun.com/experience/detail?tagName=facebody&children=DetectLivingFace&spm=a2cio.27993362), [infrared face liveness detection](https://vision.aliyun.com/experience/detail?tagName=facebody&children=DetectInfraredLivingFace&spm=a2cio.27993362), [video liveness detection](https://vision.aliyun.com/experience/detail?tagName=facebody&children=DetectVideoLivingFace&spm=a2cio.27993362).

RGB face liveness detection model FLRGB.

## Model description

Detects whether the face in an image is a close-range, bare-photo live face captured on an enrolled device. It suits real-time face capture scenarios where the authenticity and security of face enrolment must be verified. A face must be present in the image before liveness can be judged.

## Model performance
> Running the script above writes a sample detection image `result.png` locally (generated output is not committed to git; refer to your local run).

## How to use the model and its scope
The model judges whether the person in an image is real or a spoof; the higher the score, the more likely it is a spoof.

### Usage
- Inference: send an image; if a face is present, return the likelihood that it is a spoof.

### Target scenarios
The model targets enrolment devices and bare-photo live faces:
1. An enrolment device is hardware with an RGB camera that captures a close-range frontal bare-photo live face for authentication and access control. Typical devices are phones, access-control terminals, attendance machines and PCs.
2. A bare-photo frontal live face is an unprocessed frontal face photo of a real person (sharp, unobstructed, near-frontal) that has not been heavily retouched, stylised or synthetically generated. Common non-live faces are faces printed on paper or shown on a screen; common heavily retouched photos are posed street shots, posed portrait/travel shots and posed ID photos; other processed or generated faces include anime faces and painted faces.

### Limitations and possible bias
- 3D head-model spoofs are only moderately rejected.
- Strong lighting affects both the pass rate and the rejection rate.

### Preprocessing
The main preprocessing at test time:
- Expand the face detection box by 96/112 pixels on each side, stopping at the image border; symmetrically extend the short side of the expanded crop to match the long side, again stopping at the border; if the result is still not square, pad the short side symmetrically with 127 to make it square, resize to 128x128, then centre-crop 112x112 and feed that to the liveness model.

### Code example
```python
from modelscope.pipelines import pipeline
from modelscope.utils.constant import Tasks

face_liveness_rgb = pipeline(Tasks.face_liveness, 'damo/cv_manual_face-liveness_flrgb')
img_path = 'https://modelscope.oss-cn-beijing.aliyuncs.com/test/images/face_liveness_rgb.png'
result = face_liveness_rgb(img_path)
print(f'face liveness output: {result}.')
```

### Training
- Trained on a private dataset with the SGD optimiser, a 5-epoch warmup, an initial learning rate of 1e-2 and 20 epochs in total.

## Evaluation
On our in-house evaluation set the rejection/pass rates are 99.0% / 95.4%.

## Related face models

Face-related models on ModelScope:

- Face detection

| # | Model |
| ------------ | ------------ |
| 1 | [RetinaFace face detection](https://modelscope.cn/models/damo/cv_resnet50_face-detection_retinaface/summary) |
| 2 | [MogFace face detection - large](https://modelscope.cn/models/damo/cv_resnet101_face-detection_cvpr22papermogface/summary) |
| 3 | [TinyMog face detector - tiny](https://modelscope.cn/models/damo/cv_manual_face-detection_tinymog/summary) |
| 4 | [ULFD face detection - tiny](https://modelscope.cn/models/damo/cv_manual_face-detection_ulfd/summary) |
| 5 | [MTCNN face detection and landmark model](https://modelscope.cn/models/damo/cv_manual_face-detection_mtcnn/summary) |
| 6 | [ULFD face detection - tiny](https://modelscope.cn/models/damo/cv_manual_face-detection_ulfd/summary) |

- Face recognition

| # | Model |
| ------------ | ------------ |
| 1 | [Masked face recognition FaceMask](https://modelscope.cn/models/damo/cv_resnet_face-recognition_facemask/summary) |
| 2 | [Masked face recognition FRFM-large](https://modelscope.cn/models/damo/cv_manual_face-recognition_frfm/summary) |
| 3 | [IR face recognition FRIR](https://modelscope.cn/models/damo/cv_manual_face-recognition_frir/summary) |
| 4 | [ArcFace face recognition](https://modelscope.cn/models/damo/cv_ir50_face-recognition_arcface/summary) |
| 5 | [IR face recognition FRIR](https://modelscope.cn/models/damo/cv_manual_face-recognition_frir/summary) |

- Face liveness

| # | Model |
| ------------ | ------------ |
| 1 | [Face liveness detection - IR](https://modelscope.cn/models/damo/cv_manual_face-liveness_flir/summary) |
| 2 | [Face liveness detection - RGB](https://modelscope.cn/models/damo/cv_manual_face-liveness_flrgb/summary) |
| 3 | [Silent liveness detection - colourful-screen](https://modelscope.cn/models/damo/cv_manual_face-liveness_flxc/summary) |

- Facial landmarks

| # | Model |
| ------------ | ------------ |
| 1 | [FLCM facial landmark confidence model](https://modelscope.cn/models/damo/cv_manual_facial-landmark-confidence_flcm/summary) |

- Face attributes and expressions

| # | Model |
| ------------ | ------------ |
| 1 | [Facial expression recognition FER](https://modelscope.cn/models/damo/cv_vgg19_facial-expression-recognition_fer/summary) |
| 2 | [Face attribute recognition FairFace](https://modelscope.cn/models/damo/cv_resnet34_face-attribute-recognition_fairface/summary) |

## Provenance
The model and code are our own work.
